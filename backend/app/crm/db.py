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
from sqlalchemy.exc import DBAPIError, OperationalError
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
        kwargs: dict = {"pool_pre_ping": True}
        if not url.startswith("sqlite"):
            kwargs.update(
                pool_size=5,
                max_overflow=5,
                pool_timeout=30,
                # Stay below the common MySQL idle timeout; pre-ping is still
                # needed because hosted database timeouts can be lower.
                pool_recycle=1800,
            )
        _engine = create_async_engine(url, **kwargs)
        if url.startswith("mysql+aiomysql"):
            # SQLAlchemy 2.0.36's PyMySQL dialect can call ping() without an
            # argument when its wrapped aiomysql adapter requires reconnect.
            # Force the safe False argument on this CRM-only engine so pre-ping
            # can validate pooled MySQL connections without changing the shared
            # SQLAlchemy package or the main application's engine.
            _engine.sync_engine.dialect._send_false_to_ping = True
    return _engine


async def _rollback_safely(session: AsyncSession, original_error: BaseException) -> None:
    """Keep the request's first exception if a dead connection cannot roll back."""
    try:
        await session.rollback()
    except Exception as rollback_error:  # noqa: BLE001
        logger.error(
            "contacts_database_rollback_failed",
            original_error_type=type(original_error).__name__,
            rollback_error_type=type(rollback_error).__name__,
        )
        try:
            # A broken connection must not be returned to the pool. invalidate()
            # expunges the session and discards the connection if one is present.
            await session.invalidate()
        except Exception as invalidate_error:  # noqa: BLE001
            logger.error(
                "contacts_database_connection_invalidation_failed",
                error_type=type(invalidate_error).__name__,
            )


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
        except DBAPIError as exc:
            # Log safe driver metadata before cleanup so a rollback failure cannot
            # hide the original DB error. Never log a URL or bound query values.
            driver_args = getattr(exc.orig, "args", ())
            driver_code = driver_args[0] if driver_args and isinstance(driver_args[0], int) else None
            logger.error(
                "contacts_database_operation_failed",
                error_type=type(exc).__name__,
                driver_error_type=type(exc.orig).__name__,
                driver_error_code=driver_code,
                connection_invalidated=exc.connection_invalidated,
            )
            await _rollback_safely(session, exc)
            if isinstance(exc, OperationalError) or exc.connection_invalidated:
                # Connection refused, credentials rejected, or a dropped connection.
                raise ContactsDatabaseError() from exc
            raise
        except BaseException as exc:
            # This includes request cancellation. Cleanup is attempted, but any
            # cleanup failure is secondary and the original exception is re-raised.
            await _rollback_safely(session, exc)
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
