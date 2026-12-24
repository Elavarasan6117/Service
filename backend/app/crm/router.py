"""HTTP routes for the Customer Directory.

Every route checks its permission on the server.
  * Search and record: any role with CONTACTS_SEARCH_BASIC. Each request reads the
    connected Excel sheet again. Only the matching customers are returned, and a
    record is returned only for the one row the user selected.
  * Test and save the connection: CONTACTS_MANAGE (Admin) only.
The spreadsheet link is never returned to any role. Nothing read from the sheet is stored.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, rate_limit, require
from app.core.config import settings
from app.core.enums import Permission
from app.core.errors import ValidationError
from app.crm import service, source
from app.crm.db import get_contacts_db
from app.crm.links import candidate_urls

router = APIRouter(prefix="/contacts", tags=["contacts"])

ContactsDb = Annotated[AsyncSession, Depends(get_contacts_db)]
ManageUser = Annotated[CurrentUser, Depends(require(Permission.CONTACTS_MANAGE))]
BasicUser = Annotated[CurrentUser, Depends(require(Permission.CONTACTS_SEARCH_BASIC))]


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


def _checked_link(url: str | None) -> str:
    """Refuse anything that is not a supported shared link before downloading it."""
    if not url or not url.strip():
        raise ValidationError("Paste a shared spreadsheet link.")
    cleaned = url.strip()
    candidate_urls(cleaned)  # raises ValidationError for unsupported hosts
    return cleaned


# --- Regular users: search and record ----------------------------------------


@router.get("/status")
async def directory_status(user: BasicUser, session: ContactsDb) -> dict[str, Any]:
    return source.public_status(await source.get_connection(session))


@router.get("/search")
async def search(
    user: BasicUser,
    session: ContactsDb,
    _: Annotated[None, Depends(rate_limit(settings.RATE_LIMIT_AUTOCOMPLETE_PER_MINUTE, "contacts-search"))],
    q: Annotated[str, Query(max_length=100)],
) -> dict[str, Any]:
    """Read the Excel sheet now and return the customers that match the name."""
    query = service.clean_query(q)
    _, _, rows = await source.read_connected(session)
    matches, total = service.match_rows(rows, query)
    return {
        "found": total > 0,
        "total": total,
        "items": [service.public_row(row) for row in matches],
        "truncated": total > len(matches),
    }


@router.get("/record")
async def record(
    user: BasicUser,
    session: ContactsDb,
    line: Annotated[int, Query(ge=1)],
    name: Annotated[str, Query(min_length=1, max_length=255)],
    company: Annotated[str | None, Query(max_length=255)] = None,
    customer_ref: Annotated[str | None, Query(max_length=64)] = None,
) -> dict[str, Any]:
    """The complete row for one selected customer, read from the sheet now.

    The row is returned only if it still holds the same customer that was
    selected. Otherwise the sheet has changed, and the user must search again.
    """
    _, _, rows = await source.read_connected(session)
    row = service.find_row(rows, line)
    if row is None or not service.same_customer(row, name, company, customer_ref):
        raise source.StaleSelectionError()
    return service.profile(row)


# --- Admin: connection -------------------------------------------------------


@router.get("/source")
async def connection_status(user: ManageUser, session: ContactsDb) -> dict[str, Any]:
    return source.status_payload(await source.get_connection(session))


@router.post("/source/test")
async def test_connection(
    user: ManageUser,
    url: Annotated[str | None, Form()] = None,
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Access and read the link, then report what was found. Saves nothing."""
    cleaned = _checked_link(url)
    return await source.test_connection(cleaned, sheet, _parse_mapping(mapping))


@router.post("/source", status_code=201)
async def save_connection(
    user: ManageUser,
    session: ContactsDb,
    url: Annotated[str | None, Form()] = None,
    sheet: Annotated[str | None, Form()] = None,
    mapping: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Connect or replace the Excel link. It is saved only after it reads correctly."""
    cleaned = _checked_link(url)
    return await source.save_connection(session, cleaned, sheet, _parse_mapping(mapping), user.username)
