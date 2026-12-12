"""The connected spreadsheet: connect, sync, status.

A sync is all-or-nothing. The directory is replaced in one transaction, so a
failed sync leaves the last good data in place and records the error for the
Admin. Two syncs cannot overlap: a sync claims the source row first.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, DuplicateResourceError, ValidationError
from app.core.logging import get_logger
from app.crm import service
from app.crm.links import fetch_bytes
from app.crm.models import SOURCE_ROW_ID, CustomerSource
from app.crm.parser import read_spreadsheet

logger = get_logger(__name__)

KIND_NONE = "NONE"
KIND_UPLOAD = "UPLOAD"
KIND_LINK = "LINK"

# Minutes between automatic syncs. 0 means manual only.
SYNC_INTERVALS = (0, 15, 60, 360, 1440)
# A sync that has been "running" this long is assumed to have crashed.
STALE_SYNC_MINUTES = 15

Loader = Any  # async () -> (file name, bytes)


def guess_name(data: bytes) -> str:
    # A link has no reliable file name. Choose by content: .xlsx files are zip archives.
    return "linked.xlsx" if data.startswith(b"PK\x03\x04") else "linked.csv"


async def get_source(session: AsyncSession) -> CustomerSource:
    row = await session.get(CustomerSource, SOURCE_ROW_ID)
    if row is None:
        session.add(CustomerSource(id=SOURCE_ROW_ID, kind=KIND_NONE, sync_interval_minutes=0, record_count=0))
        try:
            await session.commit()
        except IntegrityError:
            # Another worker created the row first. Use theirs.
            await session.rollback()
        row = await session.get(CustomerSource, SOURCE_ROW_ID)
    assert row is not None
    return row


async def _claim(session: AsyncSession) -> bool:
    await get_source(session)  # the claim below needs the row to exist
    now = service.utc_now()
    stale_before = now - timedelta(minutes=STALE_SYNC_MINUTES)
    result = await session.execute(
        update(CustomerSource)
        .where(
            CustomerSource.id == SOURCE_ROW_ID,
            or_(
                CustomerSource.sync_started_at.is_(None),
                CustomerSource.sync_started_at < stale_before,
            ),
        )
        .values(sync_started_at=now)
    )
    await session.commit()
    return result.rowcount == 1


async def _record_failure(session: AsyncSession, message: str) -> None:
    source = await get_source(session)
    now = service.utc_now()
    source.last_attempt_at = now
    source.last_error = message[:500]
    source.last_error_at = now
    source.sync_started_at = None
    await session.commit()


async def sync(
    session: AsyncSession,
    loader: Loader,
    *,
    sheet_name: str | None,
    requested_mapping: dict[str, str] | None,
    username: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read the spreadsheet and replace the directory with it.

    ``config`` is applied only when the sync succeeds, so a failed attempt to
    connect a new file leaves the working connection untouched.
    """
    if not await _claim(session):
        raise DuplicateResourceError("A sync is already running. Try again in a minute.")

    started = service.utc_now()
    try:
        file_name, data = await loader()
        sheets = read_spreadsheet(file_name, data)
        sheet = service.choose_sheet(sheets, sheet_name)
        mapping = service.resolve_mapping(sheet, requested_mapping)
        built = service.build_records(sheet, mapping)
        if not built.records:
            raise ValidationError(
                "No customers with a name were found in this sheet, so the directory was left unchanged."
            )

        await service.replace_records(session, built.records, started)

        source = await get_source(session)
        if config:
            source.kind = config["kind"]
            source.file_name = config.get("file_name")
            source.source_url = config.get("source_url")
            source.sync_interval_minutes = config.get("sync_interval_minutes", 0)
            source.connected_by = username[:64]
        source.sheet_name = sheet.name[:128]
        source.column_mapping = mapping
        if config:
            source.mapping_override = dict(requested_mapping) if requested_mapping else None
        source.record_count = len(built.records)
        source.last_synced_at = started
        source.last_attempt_at = started
        source.last_error = None
        source.last_error_at = None
        source.sync_started_at = None
        await session.commit()
    except Exception as exc:
        await session.rollback()
        if isinstance(exc, AppError):
            message = exc.message
        else:
            logger.exception("customer_directory_sync_failed")
            message = "The sync failed unexpectedly. The server log has the details."
        await _record_failure(session, message)
        raise

    logger.info("customer_directory_synced", records=len(built.records), rejected=len(built.rejected))
    return {
        "sheetName": sheet.name,
        "recordCount": len(built.records),
        "rejected": len(built.rejected),
        "duplicatesCollapsed": built.duplicates_collapsed,
        "syncedAt": service.iso_utc(started),
        "rejectedSample": [
            {"line": r.line, "reason": r.reason} for r in built.rejected[:service.PREVIEW_REJECTS]
        ],
    }


async def refresh_link(session: AsyncSession, username: str = "scheduler") -> dict[str, Any]:
    """Re-read the connected link with its saved sheet and column mapping."""
    source = await get_source(session)
    # Copy what the sync needs before any commit, because commits expire ORM objects.
    kind = source.kind
    url = source.source_url
    sheet_name = source.sheet_name
    mapping = dict(source.mapping_override) if source.mapping_override else None

    if kind != KIND_LINK or not url:
        raise ValidationError(
            "Only a connected spreadsheet link can be refreshed. An uploaded file is a fixed copy: "
            "upload a new file to change it, or connect a link to keep it in sync."
        )

    async def loader() -> tuple[str, bytes]:
        data = await fetch_bytes(url)
        return guess_name(data), data

    return await sync(
        session,
        loader,
        sheet_name=sheet_name,
        requested_mapping=mapping,
        username=username,
    )


def is_due(source: CustomerSource, now: datetime) -> bool:
    """Whether the scheduler should refresh this source now."""
    if source.kind != KIND_LINK or not source.source_url or source.sync_interval_minutes <= 0:
        return False
    if source.last_attempt_at is None:
        return True
    return now - source.last_attempt_at >= timedelta(minutes=source.sync_interval_minutes)


def validate_interval(minutes: int) -> int:
    if minutes not in SYNC_INTERVALS:
        allowed = ", ".join(str(m) for m in SYNC_INTERVALS)
        raise ValidationError(f"Sync interval must be one of: {allowed} minutes.")
    return minutes


def _link_label(url: str | None) -> str | None:
    if not url:
        return None
    host = urlparse(url).hostname or "link"
    return f"Linked spreadsheet ({host})"


def status_payload(source: CustomerSource) -> dict[str, Any]:
    """Everything the Admin page shows. The link itself is never included."""
    if source.kind == KIND_NONE:
        state = "NOT_CONNECTED"
    elif source.last_error:
        state = "ERROR"
    else:
        state = "OK"
    syncing = bool(
        source.sync_started_at
        and source.sync_started_at > service.utc_now() - timedelta(minutes=STALE_SYNC_MINUTES)
    )
    return {
        "state": state,
        "kind": source.kind,
        "sourceLabel": source.file_name if source.kind == KIND_UPLOAD else _link_label(source.source_url),
        "fileName": source.file_name,
        "sheetName": source.sheet_name,
        "columnMapping": source.column_mapping or {},
        "syncIntervalMinutes": source.sync_interval_minutes,
        "recordCount": source.record_count,
        "lastSyncedAt": service.iso_utc(source.last_synced_at),
        "lastAttemptAt": service.iso_utc(source.last_attempt_at),
        "lastError": source.last_error,
        "lastErrorAt": service.iso_utc(source.last_error_at),
        "canRefresh": source.kind == KIND_LINK,
        "syncing": syncing,
    }


def public_status(source: CustomerSource) -> dict[str, Any]:
    """What a regular user may see: whether the directory is ready, and when it was updated."""
    return {
        "connected": source.kind != KIND_NONE and source.last_synced_at is not None,
        "lastSyncedAt": service.iso_utc(source.last_synced_at),
    }
