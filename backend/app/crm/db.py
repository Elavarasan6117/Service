"""Separate database for the customer contacts feature.

Nothing here touches the serviceability database. The contacts tables live in
their own database (CRM_DATABASE_URL), with their own declarative base, so the
serviceability Alembic migrations never see them and cannot alter them.

When CRM_DATABASE_URL is empty the feature is off: every contacts endpoint
answers 503 and the rest of the application is unaffected.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from fastapi import status
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings
from app.core.errors import AppError
from app.core.logging import get_logger

logger = get_logger(__name__)


class ContactsUnavailableError(AppError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "CONTACTS_NOT_CONFIGURED"


class ContactsDatabaseError(AppError):
    """The contacts database refused or dropped the connection (wrong password, host not allowed, down)."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "CONTACTS_DATABASE_UNAVAILABLE"
    message = (
        "The customer directory database could not be reached. "
        "Check CRM_DATABASE_URL and the database's remote access settings."
    )


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def contacts_enabled() -> bool:
    return bool(settings.CRM_DATABASE_URL.strip())


def _get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        url = settings.CRM_DATABASE_URL.strip()
        kwargs: dict = {}
        if not url.startswith("sqlite"):
            kwargs.update(pool_size=5, max_overflow=5, pool_recycle=1800)
            # SQLAlchemy's pre-ping calls ping() in a form aiomysql 0.2.0 rejects
            # ("missing 'reconnect'"), which fails every search. MySQL connections are
            # recycled instead; other databases keep the pre-ping check.
            if not url.startswith("mysql"):
                kwargs["pool_pre_ping"] = True
        else:
            kwargs["pool_pre_ping"] = True
        _engine = create_async_engine(url, **kwargs)
    return _engine


def get_contacts_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            bind=_get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    return _sessionmaker


async def get_contacts_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency for the contacts database."""
    if not contacts_enabled():
        raise ContactsUnavailableError(
            "The customer contacts database is not configured. "
            "Set CRM_DATABASE_URL to enable this feature."
        )
    async with get_contacts_sessionmaker()() as session:
        try:
            yield session
        except OperationalError as exc:
            # Connection refused, bad credentials or host not allowed. Report it as a
            # proper 503 so the browser still gets CORS headers and the admin sees why.
            await session.rollback()
            logger.error("contacts_database_unavailable", error=str(exc.orig))
            raise ContactsDatabaseError() from exc
        except Exception:
            await session.rollback()
            raise


async def create_contacts_schema() -> None:
    """Create contacts tables if they are missing. Safe to run on every start.

    Phase 1 uses create_all. Versioned Alembic migrations for this database
    should replace it before the feature holds data that must be kept across
    schema changes.
    """
    if not contacts_enabled():
        return
    from app.crm.models import ContactsBase
    from app.crm.source import get_connection

    async with _get_engine().begin() as conn:
        await conn.run_sync(ContactsBase.metadata.create_all)
    # The connection settings always have exactly one row. Create it on first start.
    async with get_contacts_sessionmaker()() as session:
        await get_connection(session)


async def dispose_contacts_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
