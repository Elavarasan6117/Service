"""Contacts database pooling and error cleanup regressions."""

from __future__ import annotations

import pytest
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.crm import db


@pytest.mark.asyncio
async def test_mysql_contacts_engine_checks_connections_before_checkout(monkeypatch):
    await db.dispose_contacts_engine()
    monkeypatch.setattr(
        settings,
        "CRM_DATABASE_URL",
        "mysql+aiomysql://user:password@localhost:3306/contacts",
    )
    try:
        engine = db._get_engine()
        assert engine.pool._pre_ping is True
        assert engine.pool._recycle == 1800
        assert engine.pool.size() == 5
        assert engine.sync_engine.dialect._send_false_to_ping is True

        class PingProbe:
            reconnect = None

            def ping(self, reconnect):
                self.reconnect = reconnect

        probe = PingProbe()
        assert engine.sync_engine.dialect.do_ping(probe) is True
        assert probe.reconnect is False
    finally:
        await db.dispose_contacts_engine()


@pytest.mark.asyncio
async def test_rollback_failure_does_not_replace_original_database_error(monkeypatch):
    class BrokenSession:
        invalidated = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def rollback(self):
            raise RuntimeError("closed transport")

        async def invalidate(self):
            self.invalidated = True

    session = BrokenSession()
    monkeypatch.setattr(db, "contacts_enabled", lambda: True)
    monkeypatch.setattr(db, "get_contacts_sessionmaker", lambda: lambda: session)
    dependency = db.get_contacts_db()
    assert await dependency.__anext__() is session

    original = OperationalError("SELECT 1", {}, RuntimeError("database connection lost"))
    with pytest.raises(db.ContactsDatabaseError) as raised:
        await dependency.athrow(original)

    assert raised.value.__cause__ is original
    assert session.invalidated is True


@pytest.mark.asyncio
async def test_cleanup_failure_does_not_replace_non_database_request_error(monkeypatch):
    class BrokenSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def rollback(self):
            raise RuntimeError("closed transport")

        async def invalidate(self):
            pass

    monkeypatch.setattr(db, "contacts_enabled", lambda: True)
    monkeypatch.setattr(db, "get_contacts_sessionmaker", lambda: lambda: BrokenSession())
    dependency = db.get_contacts_db()
    await dependency.__anext__()

    original = ValueError("sheet read failed")
    with pytest.raises(ValueError) as raised:
        await dependency.athrow(original)

    assert raised.value is original
