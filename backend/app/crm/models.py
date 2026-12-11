"""Tables for the customer contacts feature (separate database)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, String, Text, Uuid, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class ContactsBase(DeclarativeBase):
    """Its own metadata: these tables never join the serviceability schema."""


# Own mixins, not the shared ones in app.db.base. The shared primary key uses the
# PostgreSQL-only UUID type, and this database is MySQL. Generic Uuid works on both.
class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.current_timestamp(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
        index=True,
    )


class ContactImportBatch(UUIDPrimaryKeyMixin, CreatedAtMixin, ContactsBase):
    """One committed import. Append-only history for the Admin."""

    __tablename__ = "crm_import_batches"

    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    sheet_name: Mapped[str] = mapped_column(String(128), nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="UPLOAD")
    # Set for LINK imports, so the Admin can re-sync from the same link.
    source_url: Mapped[str | None] = mapped_column(String(1024))
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    total_records: Mapped[int] = mapped_column(nullable=False, default=0)
    inserted: Mapped[int] = mapped_column(nullable=False, default=0)
    updated: Mapped[int] = mapped_column(nullable=False, default=0)
    skipped_duplicates: Mapped[int] = mapped_column(nullable=False, default=0)
    skipped_new: Mapped[int] = mapped_column(nullable=False, default=0)
    rejected: Mapped[int] = mapped_column(nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="COMMITTED")
    created_by_username: Mapped[str] = mapped_column(String(64), nullable=False)


class Contact(UUIDPrimaryKeyMixin, TimestampMixin, ContactsBase):
    """A customer contact imported from a spreadsheet.

    Known fields are stored in their own indexed columns. Every original
    spreadsheet column, including custom ones, is kept verbatim in ``extra``
    under its original header, so nothing from the source file is lost.
    """

    __tablename__ = "crm_contacts"
    __table_args__ = (
        Index("ix_crm_contacts_name_search", "name_search"),
        Index("ix_crm_contacts_company_search", "company_search"),
    )

    customer_ref: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Lower-cased copy used for case-insensitive search.
    name_search: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[str | None] = mapped_column(String(255))
    company_search: Mapped[str | None] = mapped_column(String(255))
    contact_person: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(20), index=True)
    email: Mapped[str | None] = mapped_column(String(255), index=True)
    gst: Mapped[str | None] = mapped_column(String(32))
    address: Mapped[str | None] = mapped_column(Text)
    # Duplicate key: "e:<email>" or "p:<phone>". NULL when neither exists, in which
    # case the row cannot be matched and is always treated as new.
    dedupe_key: Mapped[str | None] = mapped_column(String(320), unique=True)
    extra: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    source_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), index=True)
