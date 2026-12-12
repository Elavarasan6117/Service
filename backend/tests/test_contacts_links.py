"""Excel link import: link handling, download safety, preview, import and re-sync."""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from datetime import timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.errors import ValidationError
from app.crm import links
from app.crm.db import get_contacts_db
from app.crm.models import ContactsBase, CustomerSource
from app.crm.service import utc_now
from tests.conftest import auth_headers

CSV_V1 = b"Customer Name,Mobile,Email\nRavi Kumar,9840012345,ravi@kumar.in\nPriya Shah,9841012345,\n"
CSV_V2 = b"Customer Name,Company Name,Mobile,Email\nRavi Kumar,Kumar Traders,9840012345,ravi@kumar.in\nNew Person,,9000000001,\n"


@pytest_asyncio.fixture
async def crm_session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'crm-links.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(ContactsBase.metadata.create_all)
    maker = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def link_client(client, crm_session):
    from app.main import app as fastapi_app

    async def _override():
        yield crm_session

    fastapi_app.dependency_overrides[get_contacts_db] = _override
    yield client
    fastapi_app.dependency_overrides.pop(get_contacts_db, None)


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _serve(monkeypatch, responses: dict[str, httpx.Response]):
    """Route every outgoing download to canned responses, keyed by URL prefix."""
    real_client = _REAL_ASYNC_CLIENT

    def handler(request: httpx.Request) -> httpx.Response:
        for prefix, response in responses.items():
            if str(request.url).startswith(prefix):
                return response
        return httpx.Response(404)

    def factory(**kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(links.httpx, "AsyncClient", factory)


# --- URL handling ----------------------------------------------------------


def test_google_sheet_link_becomes_xlsx_export():
    url = "https://docs.google.com/spreadsheets/d/ABC_123-x/edit?gid=0#gid=0"
    assert links.download_url_for(url) == "https://docs.google.com/spreadsheets/d/ABC_123-x/export?format=xlsx"


def test_onedrive_link_tries_file_url_then_shares_api():
    url = "https://1drv.ms/x/s!AbCdEf"
    first, second = links.candidate_urls(url)
    assert first == "https://1drv.ms/x/s!AbCdEf?download=1"
    assert second.startswith("https://api.onedrive.com/v1.0/shares/u!")
    assert second.endswith("/root/content")


def test_download_flag_replaces_existing_value():
    result = links._with_download_flag("https://riotain-my.sharepoint.com/:x:/r/a?e=ab&download=0")
    assert result == "https://riotain-my.sharepoint.com/:x:/r/a?e=ab&download=1"


@pytest.mark.asyncio
async def test_sharepoint_falls_back_to_shares_api(monkeypatch):
    link = "https://riotain-my.sharepoint.com/:x:/r/personal/a/b?e=xyz"
    # The file URL returns a sign-in page; the shares API returns the workbook.
    _serve(
        monkeypatch,
        {
            "https://riotain-my.sharepoint.com/": httpx.Response(
                200, headers={"content-type": "text/html"}, content=b"<html>Sign in</html>"
            ),
            "https://api.onedrive.com/": httpx.Response(
                200, headers={"content-type": "application/octet-stream"}, content=_xlsx(CSV_V1)
            ),
        },
    )
    data = await links.fetch_bytes(link)
    assert data.startswith(b"PK\x03\x04")


@pytest.mark.asyncio
async def test_network_failure_is_a_clear_validation_error(monkeypatch):
    """A DNS, timeout or refused connection must not escape as a server error."""
    real_client = _REAL_ASYNC_CLIENT

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name resolution failed", request=request)

    monkeypatch.setattr(
        links.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    with pytest.raises(ValidationError) as info:
        await links.fetch_bytes("https://docs.google.com/spreadsheets/d/abc/edit")
    assert "could not be reached" in info.value.message


@pytest.mark.asyncio
async def test_sharepoint_reports_sharing_help_when_every_candidate_fails(monkeypatch):
    link = "https://riotain-my.sharepoint.com/:x:/r/personal/a/b?e=xyz"
    _serve(
        monkeypatch,
        {
            "https://riotain-my.sharepoint.com/": httpx.Response(400),
            "https://api.onedrive.com/": httpx.Response(400),
        },
    )
    with pytest.raises(ValidationError) as info:
        await links.fetch_bytes(link)
    assert info.value.message == links.SHARING_HELP


@pytest.mark.parametrize(
    "url",
    [
        "http://docs.google.com/spreadsheets/d/abc/edit",  # not https
        "https://evil.example.com/file.xlsx",  # not an allowed host
        "https://docs.google.com/document/d/abc/edit",  # not a spreadsheet
        "https://localhost/secret",
    ],
)
def test_unsafe_or_unsupported_links_are_refused(url):
    with pytest.raises(ValidationError):
        links.download_url_for(url)


# --- Download safety --------------------------------------------------------


@pytest.mark.asyncio
async def test_redirect_to_disallowed_host_is_refused(monkeypatch):
    _serve(
        monkeypatch,
        {
            "https://docs.google.com/": httpx.Response(
                302, headers={"location": "https://attacker.example.com/steal"}
            ),
        },
    )
    with pytest.raises(ValidationError):
        await links.fetch_bytes("https://docs.google.com/spreadsheets/d/abc/edit")


@pytest.mark.asyncio
async def test_google_export_redirect_to_content_host_is_followed(monkeypatch):
    """Google sends the exported file from its content host; that must work."""
    _serve(
        monkeypatch,
        {
            "https://docs.google.com/": httpx.Response(
                307,
                headers={
                    "location": "https://doc-0g-2g-sheets.googleusercontent.com/export/abc?format=xlsx"
                },
            ),
            "https://doc-0g-2g-sheets.googleusercontent.com/": httpx.Response(
                200,
                headers={"content-type": "application/octet-stream"},
                content=_xlsx(CSV_V1),
            ),
        },
    )
    data = await links.fetch_bytes("https://docs.google.com/spreadsheets/d/abc/edit")
    assert data.startswith(b"PK\x03\x04")


@pytest.mark.asyncio
async def test_sign_in_page_is_refused(monkeypatch):
    _serve(
        monkeypatch,
        {
            "https://docs.google.com/": httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=b"<!doctype html><html>Sign in</html>",
            ),
        },
    )
    with pytest.raises(ValidationError) as info:
        await links.fetch_bytes("https://docs.google.com/spreadsheets/d/abc/edit")
    assert "sharing" in info.value.message.lower()


@pytest.mark.asyncio
async def test_oversize_download_is_refused(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CRM_IMPORT_MAX_BYTES", 10)
    _serve(
        monkeypatch,
        {"https://docs.google.com/": httpx.Response(200, content=b"x" * 100)},
    )
    with pytest.raises(ValidationError):
        await links.fetch_bytes("https://docs.google.com/spreadsheets/d/abc/edit")


# --- Routes ------------------------------------------------------------------


def _xlsx(csv_bytes: bytes) -> bytes:
    """Build a real .xlsx from CSV rows, since Google exports .xlsx."""
    import io

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Customers"
    for line in csv_bytes.decode("utf-8").splitlines():
        sheet.append(line.split(","))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# --- Connected link: connect, sync, failures, interval, scheduler -------------

SHEET_URL = "https://docs.google.com/spreadsheets/d/SHEET1/edit#gid=0"
EXPORT_PREFIX = "https://docs.google.com/spreadsheets/d/SHEET1/export"


def _ok_xlsx(csv_bytes: bytes) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=_xlsx(csv_bytes))


async def _connect_link(client, user, interval: str = "60"):
    return await client.post(
        "/api/v1/contacts/source",
        headers=auth_headers(user),
        data={"url": SHEET_URL, "syncIntervalMinutes": interval},
    )


async def _names(client, user, q: str) -> list[str]:
    response = await client.get("/api/v1/contacts/search", headers=auth_headers(user), params={"q": q})
    return [item["name"] for item in response.json()["items"]]


@pytest.mark.asyncio
async def test_link_connects_syncs_and_never_shows_the_link(link_client, admin_user, monkeypatch):
    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V1)})
    connect = await _connect_link(link_client, admin_user)
    assert connect.status_code == 201, connect.text

    body = connect.json()
    assert body["sync"]["recordCount"] == 2
    assert body["status"]["state"] == "OK"
    assert body["status"]["sourceLabel"] == "Linked spreadsheet (docs.google.com)"
    assert body["status"]["syncIntervalMinutes"] == 60
    assert "SHEET1" not in connect.text
    assert "/spreadsheets/" not in connect.text


@pytest.mark.asyncio
async def test_manual_sync_applies_added_changed_and_removed_rows(link_client, admin_user, monkeypatch):
    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V1)})
    await _connect_link(link_client, admin_user)
    assert await _names(link_client, admin_user, "priya") == ["Priya Shah"]

    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V2)})
    sync = await link_client.post("/api/v1/contacts/source/sync", headers=auth_headers(admin_user))
    assert sync.status_code == 200, sync.text
    assert sync.json()["sync"]["recordCount"] == 2

    assert await _names(link_client, admin_user, "priya") == []  # removed from the sheet
    assert await _names(link_client, admin_user, "new person") == ["New Person"]  # added
    traders = await link_client.get(
        "/api/v1/contacts/search", headers=auth_headers(admin_user), params={"q": "kumar traders"}
    )
    assert [i["company"] for i in traders.json()["items"]] == ["Kumar Traders"]  # changed


@pytest.mark.asyncio
async def test_failed_link_sync_keeps_last_good_data_and_records_the_error(link_client, admin_user, monkeypatch):
    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V1)})
    await _connect_link(link_client, admin_user)

    _serve(monkeypatch, {EXPORT_PREFIX: httpx.Response(403)})
    failed = await link_client.post("/api/v1/contacts/source/sync", headers=auth_headers(admin_user))
    assert failed.status_code == 400
    assert "Anyone with the link" in failed.json()["error"]["message"]

    status = (await link_client.get("/api/v1/contacts/source", headers=auth_headers(admin_user))).json()
    assert status["state"] == "ERROR"
    assert "Anyone with the link" in status["lastError"]
    assert status["lastErrorAt"] is not None
    assert status["recordCount"] == 2
    assert await _names(link_client, admin_user, "ravi") == ["Ravi Kumar"]


@pytest.mark.asyncio
async def test_a_second_sync_is_refused_while_one_is_running(link_client, admin_user, crm_session, monkeypatch):
    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V1)})
    await _connect_link(link_client, admin_user)

    row = await crm_session.get(CustomerSource, 1)
    row.sync_started_at = utc_now()
    await crm_session.commit()

    response = await link_client.post("/api/v1/contacts/source/sync", headers=auth_headers(admin_user))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DUPLICATE_RESOURCE"


@pytest.mark.asyncio
async def test_interval_must_be_one_of_the_allowed_values(link_client, admin_user, monkeypatch):
    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V1)})
    await _connect_link(link_client, admin_user)
    headers = auth_headers(admin_user)

    refused = await link_client.patch("/api/v1/contacts/source", headers=headers, json={"syncIntervalMinutes": 7})
    assert refused.status_code == 400

    accepted = await link_client.patch("/api/v1/contacts/source", headers=headers, json={"syncIntervalMinutes": 360})
    assert accepted.status_code == 200
    assert accepted.json()["syncIntervalMinutes"] == 360


@pytest.mark.asyncio
async def test_scheduler_refreshes_a_link_only_when_it_is_due(link_client, admin_user, crm_session, monkeypatch):
    from app.crm import scheduler

    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V1)})
    await _connect_link(link_client, admin_user, interval="15")

    maker = async_sessionmaker(bind=crm_session.bind, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(scheduler, "contacts_enabled", lambda: True)
    monkeypatch.setattr(scheduler, "get_contacts_sessionmaker", lambda: maker)

    assert await scheduler.run_once() is False  # synced a moment ago: not due

    row = await crm_session.get(CustomerSource, 1)
    row.last_attempt_at = utc_now() - timedelta(minutes=20)
    await crm_session.commit()

    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(CSV_V2)})
    assert await scheduler.run_once() is True
    assert await _names(link_client, admin_user, "new person") == ["New Person"]


@pytest.mark.asyncio
async def test_uploaded_source_is_never_refreshed_by_the_scheduler(crm_session, monkeypatch):
    from app.crm import scheduler
    from app.crm.source import get_source, is_due

    row = await get_source(crm_session)
    row.kind = "UPLOAD"
    row.sync_interval_minutes = 15
    row.last_attempt_at = None
    await crm_session.commit()
    assert is_due(row, utc_now()) is False

    maker = async_sessionmaker(bind=crm_session.bind, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(scheduler, "contacts_enabled", lambda: True)
    monkeypatch.setattr(scheduler, "get_contacts_sessionmaker", lambda: maker)
    assert await scheduler.run_once() is False
