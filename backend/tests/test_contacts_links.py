"""Excel link import: link handling, download safety, preview, import and re-sync."""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from app.core.errors import ValidationError
from app.crm import links
from app.crm.db import get_contacts_db
from app.crm.models import Contact, ContactsBase
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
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


@pytest.mark.asyncio
async def test_viewer_cannot_use_link_routes(link_client, viewer_user):
    response = await link_client.post(
        "/api/v1/contacts/imports/link/preview",
        headers=auth_headers(viewer_user),
        data={"url": "https://docs.google.com/spreadsheets/d/abc/edit"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_link_preview_then_import_then_resync(link_client, admin_user, crm_session, monkeypatch):
    sheet_url = "https://docs.google.com/spreadsheets/d/SHEET1/edit#gid=0"
    export_prefix = "https://docs.google.com/spreadsheets/d/SHEET1/export"
    _serve(monkeypatch, {export_prefix: httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=_xlsx(CSV_V1))})

    preview = await link_client.post(
        "/api/v1/contacts/imports/link/preview",
        headers=auth_headers(admin_user),
        data={"url": sheet_url},
    )
    assert preview.status_code == 200
    assert preview.json()["totals"]["newRecords"] == 2

    commit = await link_client.post(
        "/api/v1/contacts/imports/link",
        headers=auth_headers(admin_user),
        data={"url": sheet_url, "mode": "ADD_NEW"},
    )
    assert commit.status_code == 201
    assert commit.json()["inserted"] == 2
    batch_id = commit.json()["batchId"]

    history = await link_client.get("/api/v1/contacts/imports", headers=auth_headers(admin_user))
    batch = next(b for b in history.json() if b["id"] == batch_id)
    assert batch["sourceType"] == "LINK"
    assert batch["canResync"] is True
    assert sheet_url not in history.text  # the link itself is never returned

    # The sheet changes: Ravi gains a company and a new person appears.
    _serve(monkeypatch, {export_prefix: httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=_xlsx(CSV_V2))})
    resync = await link_client.post(
        f"/api/v1/contacts/imports/{batch_id}/resync",
        headers=auth_headers(admin_user),
    )
    assert resync.status_code == 201
    result = resync.json()
    assert result["inserted"] == 1  # New Person is new
    assert result["updated"] == 0  # ADD_NEW never edits existing rows
    assert result["skippedDuplicates"] == 1  # Ravi already exists
    total = (await crm_session.execute(select(func.count()).select_from(Contact))).scalar_one()
    assert total == 3


@pytest.mark.asyncio
async def test_resync_refused_for_upload_batches(link_client, admin_user, crm_session):
    from app.crm.models import ContactImportBatch

    batch = ContactImportBatch(
        file_name="upload.csv",
        sheet_name="CSV",
        source_type="UPLOAD",
        mode="ADD_NEW",
        created_by_username="admin",
    )
    crm_session.add(batch)
    await crm_session.commit()
    response = await link_client.post(
        f"/api/v1/contacts/imports/{batch.id}/resync",
        headers=auth_headers(admin_user),
    )
    assert response.status_code == 400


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
