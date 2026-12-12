"""Tables for the Customer Directory (separate database).

The Excel sheet is the only source of customer information. These tables hold
the connection settings only: the sheet link, the sheet name and the column
choices. No customer records are stored here. Search reads the sheet directly.

Tables from earlier versions (crm_contacts, crm_import_batches, crm_source,
crm_customer_records) are no longer used and hold copies of customer data. See
the deployment notes for how to remove them.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class ContactsBase(DeclarativeBase):
    """Its own metadata: these tables never join the serviceability schema."""


CONNECTION_ROW_ID = 1


class CustomerConnection(ContactsBase):
    """The single Excel sheet the directory reads, with its settings. One row."""

    __tablename__ = "crm_connection"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # Admin only. Never returned by any API.
    source_url: Mapped[str | None] = mapped_column(String(1024))
    sheet_name: Mapped[str | None] = mapped_column(String(128))
    # Only the columns the Admin chose by hand. Everything else is detected on every search.
    mapping_override: Mapped[dict | None] = mapped_column(JSON)
    # The columns detected when the connection was last saved (shown to the Admin).
    column_mapping: Mapped[dict | None] = mapped_column(JSON)
    connected_at: Mapped[datetime | None] = mapped_column(DateTime)
    connected_by: Mapped[str | None] = mapped_column(String(64))
