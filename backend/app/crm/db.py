"""Separate database for the customer contacts feature.

Nothing here touches the serviceability database. The contacts tables live in
their own database (CRM_DATABASE_URL), with their own declarative base, so the
serviceability Alembic migrations never see them and cannot alter them.

When CRM_DATABASE_URL is empty the feature is off: every contacts endpoint
answers 503 and the rest of the application is unaffected.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from fastapi import Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError, OperationalError, SQLAlchemyError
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


# Below the usual MySQL idle timeout (often 5 minutes on hosted servers).
MYSQL_POOL_RECYCLE_SECONDS = 240

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def contacts_enabled() -> bool:
    return bool(settings.CRM_DATABASE_URL.strip())


def _get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        url = settings.CRM_DATABASE_URL.strip()
        kwargs: dict = {}
        is_mysql = url.startswith("mysql")
        if is_mysql:
            # Recycle before the server's idle timeout closes the connection. A pooled
            # connection that the server already closed fails with
            # "TCPTransport closed" on first use.
            kwargs.update(
                pool_size=5,
                max_overflow=5,
                pool_timeout=30,
                pool_recycle=MYSQL_POOL_RECYCLE_SECONDS,
            )
        elif url.startswith("sqlite"):
            kwargs["pool_pre_ping"] = True
        else:
            kwargs.update(pool_size=5, max_overflow=5, pool_recycle=1800, pool_pre_ping=True)
        _engine = create_async_engine(url, **kwargs)
        if is_mysql:
            # SQLAlchemy's built-in pre-ping calls ping() in a form aiomysql 0.2.0 rejects
            # ("missing 'reconnect'"), so MySQL uses this checkout check instead.
            _attach_liveness_check(_engine)
    return _engine


def _attach_liveness_check(engine: AsyncEngine) -> None:
    """Test each pooled connection with SELECT 1 when it is checked out.

    A dead connection raises DisconnectionError. SQLAlchemy then discards it and
    retries with a new connection, so the request does not fail.
    """

    @event.listens_for(engine.sync_engine, "checkout")
    def _check_alive(dbapi_connection, connection_record, connection_proxy):  # noqa: ARG001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        except Exception as exc:
            raise DisconnectionError("contacts database connection is no longer usable") from exc
        finally:
            cursor.close()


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
    """FastAPI dependency for the contacts database.

    Database errors are not caught here. FastAPI does not pass an endpoint's
    exception into a dependency with yield, so database_error_handler answers them.
    """
    if not contacts_enabled():
        raise ContactsUnavailableError(
            "The customer contacts database is not configured. "
            "Set CRM_DATABASE_URL to enable this feature."
        )
    async with get_contacts_sessionmaker()() as session:
        yield session


_CONTACTS_PATH_PREFIX = f"{settings.API_V1_PREFIX}/contacts"
_QUERY_ERROR_MESSAGE = (
    "The customer directory database returned an error. "
    "Check the backend log for this request ID."
)


async def database_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Answer any database failure with the standard error envelope.

    Registered on the app, so the response passes through the CORS middleware.
    Before this, a failed query returned a bare 500 with no CORS headers, and the
    browser showed a misleading CORS error instead of the real failure.
    Directory requests get a 503 that says what to check. Other requests get a 500.
    """
    request_id = getattr(request.state, "request_id", None)
    logger.error(
        "database_error",
        path=request.url.path,
        error_type=type(exc).__name__,
        error=str(getattr(exc, "orig", None) or exc),
        request_id=request_id,
    )
    if request.url.path.startswith(_CONTACTS_PATH_PREFIX):
        if isinstance(exc, OperationalError):
            # Connection refused, bad credentials or host not allowed.
            code, status_code = ContactsDatabaseError.code, ContactsDatabaseError.status_code
            message = ContactsDatabaseError.message
        else:
            code, status_code, message = "CONTACTS_DATABASE_ERROR", 503, _QUERY_ERROR_MESSAGE
    else:
        code, status_code = "INTERNAL_ERROR", 500
        message = "An unexpected error occurred. Give this request ID to support."
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": [], "requestId": request_id}},
    )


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
