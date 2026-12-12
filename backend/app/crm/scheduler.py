"""Automatic sync for a connected spreadsheet link.

Runs inside the application process once a minute. It refreshes the link only
when the Admin has chosen an interval and that interval has passed. Uploaded
files are fixed copies and are never refreshed automatically.

With several workers each one checks, but the database claim in source.sync
means only one performs the refresh.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress

from app.core.errors import AppError
from app.core.logging import get_logger
from app.crm import source
from app.crm.db import contacts_enabled, get_contacts_sessionmaker
from app.crm.service import utc_now

logger = get_logger(__name__)

CHECK_EVERY_SECONDS = 60


async def run_once() -> bool:
    """Refresh the link if it is due. Returns True when a refresh was attempted."""
    if not contacts_enabled():
        return False
    async with get_contacts_sessionmaker()() as session:
        row = await source.get_source(session)
        if not source.is_due(row, utc_now()):
            return False
        interval = row.sync_interval_minutes
    try:
        async with get_contacts_sessionmaker()() as session:
            await source.refresh_link(session, username="scheduler")
    except AppError as exc:
        # The failure is already recorded on the source row for the Admin to see.
        logger.warning("customer_directory_auto_sync_failed", reason=exc.code, interval_minutes=interval)
    except Exception:  # noqa: BLE001 - the loop must keep running
        logger.exception("customer_directory_auto_sync_crashed")
    return True


async def run_forever(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await run_once()
        except Exception:  # noqa: BLE001 - a bad check must not stop the loop
            logger.exception("customer_directory_scheduler_check_failed")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=CHECK_EVERY_SECONDS)
