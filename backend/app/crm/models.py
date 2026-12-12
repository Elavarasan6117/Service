"""Tables for the Customer Directory (separate database).

The directory is a searchable mirror of ONE connected spreadsheet. The
spreadsheet stays the primary source: it is only ever read, never written.

  crm_source           one row: what is connected, sync status and errors
  crm_customer_records one row per customer in the latest successful sync

Older tables from the previous contacts import (crm_import_batches, crm_contacts)
are no longer used. They are left in place untouched.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class ContactsBase(DeclarativeBase):
    """Its own metadata: these tables never join the serviceability schema."""


SOURCE_ROW_ID = 1


class CustomerSource(ContactsBase):
    """The single connected spreadsheet and the state of its last sync."""

    __tablename__ = "crm_source"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # NONE until connected, then UPLOAD (a file read once) or LINK (re-read on sync).
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE")
    file_name: Mapped[str | None] = mapped_column(String(255))
    sheet_name: Mapped[str | None] = mapped_column(String(128))
    # Admin only. Never returned by any API.
    source_url: Mapped[str | None] = mapped_column(String(1024))
    # The mapping that was detected at the last sync (shown to the Admin).
    column_mapping: Mapped[dict | None] = mapped_column(JSON)
    # Only the columns the Admin chose by hand. Everything else is re-detected at
    # each sync, so a column added to the sheet later is still picked up.
    mapping_override: Mapped[dict | None] = mapped_column(JSON)
    # 0 means manual sync only. Only LINK sources are synced automatically.
    sync_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    record_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(500))
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Set while a sync runs. Stops two syncs (manual and scheduled) overlapping.
    sync_started_at: Mapped[datetime | None] = mapped_column(DateTime)
    connected_by: Mapped[str | None] = mapped_column(String(64))


class CustomerRecord(ContactsBase):
    """One customer row from the latest successful sync.

    ``fields`` holds every column of the spreadsheet, in sheet order, as a list
    of [header, value] pairs. A list is used because MySQL sorts JSON object keys.
    """

    __tablename__ = "crm_customer_records"
    __table_args__ = (
        Index("ix_crm_customer_records_name_search", "name_search"),
        Index("ix_crm_customer_records_company_search", "company_search"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_line: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Lower-cased, whitespace-collapsed copies used for case-insensitive search.
    name_search: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[str | None] = mapped_column(String(255))
    company_search: Mapped[str | None] = mapped_column(String(255))
    customer_ref: Mapped[str | None] = mapped_column(String(64))
    fields: Mapped[list] = mapped_column(JSON, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
