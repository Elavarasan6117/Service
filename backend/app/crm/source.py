"""The connected Excel sheet: test, save, and the live read used by every search.

Every search reads the sheet again. Nothing it reads is kept. If the sheet
cannot be read, the search fails with a connection error. It never falls back
to earlier data.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ValidationError
from app.core.logging import get_logger
from app.crm import service
from app.crm.links import fetch_bytes
from app.crm.models import CONNECTION_ROW_ID, CustomerConnection
from app.crm.parser import SheetData, read_spreadsheet
from app.crm.service import Row

logger = get_logger(__name__)


class ExcelConnectionError(AppError):
    status_code = 502
    code = "EXCEL_CONNECTION_FAILED"
    message = "The connected Excel sheet could not be read."


class NotConnectedError(AppError):
    status_code = 409
    code = "EXCEL_NOT_CONNECTED"
    message = "No Excel sheet is connected yet. An administrator must connect one first."


class StaleSelectionError(AppError):
    status_code = 409
    code = "CUSTOMER_CHANGED"
    message = "This customer changed or was removed in the Excel sheet. Search again."


def guess_name(data: bytes) -> str:
    # A link has no reliable file name. Choose by content: .xlsx files are zip archives.
    return "linked.xlsx" if data.startswith(b"PK\x03\x04") else "linked.csv"


async def get_connection(session: AsyncSession) -> CustomerConnection:
    row = await session.get(CustomerConnection, CONNECTION_ROW_ID)
    if row is None:
        session.add(CustomerConnection(id=CONNECTION_ROW_ID))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()  # another worker created it first
        row = await session.get(CustomerConnection, CONNECTION_ROW_ID)
    assert row is not None
    return row


async def read_sheet(
    url: str, sheet_name: str | None, overrides: dict[str, str] | None
) -> tuple[list[SheetData], SheetData, dict[str, str], list[Row]]:
    """Download the sheet now and read its customer rows. Nothing is saved."""
    try:
        data = await fetch_bytes(url)
        sheets = read_spreadsheet(guess_name(data), data)
        sheet = service.choose_sheet(sheets, sheet_name)
        mapping = service.resolve_mapping(sheet, overrides)
    except ValidationError as exc:
        raise ExcelConnectionError(f"The Excel sheet could not be read. {exc.message}") from exc
    except Exception:
        logger.exception("excel_sheet_read_failed")
        raise ExcelConnectionError(
            "The Excel sheet could not be read. Try again, or test the connection in Directory settings."
        ) from None
    return sheets, sheet, mapping, service.rows_from_sheet(sheet, mapping)


async def read_connected(session: AsyncSession) -> tuple[SheetData, dict[str, str], list[Row]]:
    """The live read used by search. Raises if nothing is connected or the read fails."""
    conn = await get_connection(session)
    if not conn.source_url:
        raise NotConnectedError()
    # Copy the settings out first. Nothing is written during a search.
    url = conn.source_url
    sheet_name = conn.sheet_name
    overrides = dict(conn.mapping_override or {})
    # The sheet download can take much longer than the database read. End the
    # read-only transaction first so a pooled MySQL connection is not held open
    # while the external Excel/Google request is in flight.
    await session.rollback()
    _, sheet, mapping, rows = await read_sheet(url, sheet_name, overrides)
    return sheet, mapping, rows


async def test_connection(url: str, sheet_name: str | None, overrides: dict[str, str] | None) -> dict[str, Any]:
    """Read the link and report what was found. Saves nothing."""
    sheets, sheet, mapping, _ = await read_sheet(url, sheet_name, overrides)
    return service.preview_payload(sheets, sheet, mapping)


async def save_connection(
    session: AsyncSession,
    url: str,
    sheet_name: str | None,
    overrides: dict[str, str] | None,
    username: str,
) -> dict[str, Any]:
    """Save a link after proving it can be read. A failed attempt keeps the old link."""
    _, sheet, mapping, _ = await read_sheet(url, sheet_name, overrides)
    conn = await get_connection(session)
    conn.source_url = url
    conn.sheet_name = sheet.name[:128]
    conn.mapping_override = dict(overrides) if overrides else None
    conn.column_mapping = mapping
    conn.connected_at = service.utc_now()
    conn.connected_by = username[:64]
    await session.commit()
    logger.info("excel_sheet_connected", username=username)
    return status_payload(conn)


def _link_label(url: str | None) -> str | None:
    if not url:
        return None
    host = urlparse(url).hostname or "link"
    return f"Linked spreadsheet ({host})"


def status_payload(conn: CustomerConnection) -> dict[str, Any]:
    """Admin view. The link itself is never included."""
    connected = bool(conn.source_url)
    return {
        "state": "OK" if connected else "NOT_CONNECTED",
        "connected": connected,
        "sourceLabel": _link_label(conn.source_url),
        "sheetName": conn.sheet_name,
        "columnMapping": conn.column_mapping or {},
        "connectedAt": service.iso_utc(conn.connected_at),
        "connectedBy": conn.connected_by,
    }


def public_status(conn: CustomerConnection) -> dict[str, Any]:
    """What regular users see: only whether a sheet is connected."""
    return {"connected": bool(conn.source_url)}
