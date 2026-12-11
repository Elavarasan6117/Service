"""Customer contacts feature: permissions, import rules, duplicates, search.

Runs against a separate SQLite file that stands in for the contacts database,
so no serviceability data is touched.
"""

from __future__ import annotations

import io

import pytest
import pytest_asyncio
from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.crm.db import get_contacts_db
from app.crm.models import Contact, ContactsBase
from tests.conftest import auth_headers

HEADER = "Customer Name,Company Name,Mobile,Email,Address,GST No,Customer Code"

SAMPLE_CSV = "\n".join(
    [
        HEADER,
        'Ravi Kumar,Kumar Traders,+91 98400 12345,ravi@kumar.in,"12 Anna Salai",33ABCDE1234F1Z5,C-001',
        "Priya Shah,,9841012345,PRIYA@shah.in,,,",
        ",No Name Co,9800000000,x@y.com,,,",  # missing name
        "Bad Mail,,9800000001,not-an-email,,,",  # invalid email
        "Bad Phone,,12-34,,,,",  # invalid phone
        "Ravi Duplicate,,98400 12345,,,,",  # same phone as line 2 -> duplicate in file
    ]
)


@pytest_asyncio.fixture
async def crm_session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'crm.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(ContactsBase.metadata.create_all)
    maker = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def crm_client(client, crm_session):
    from app.main import app as fastapi_app

    async def _override():
        yield crm_session

    fastapi_app.dependency_overrides[get_contacts_db] = _override
    yield client
    fastapi_app.dependency_overrides.pop(get_contacts_db, None)


def _csv_upload(text: str, name: str = "contacts.csv"):
    return {"file": (name, text.encode("utf-8"), "text/csv")}


async def _count(session) -> int:
    return (await session.execute(select(func.count()).select_from(Contact))).scalar_one()


# --- Permissions ---------------------------------------------------------


@pytest.mark.asyncio
async def test_viewer_cannot_reach_admin_routes(crm_client, viewer_user):
    headers = auth_headers(viewer_user)
    preview = await crm_client.post(
        "/api/v1/contacts/imports/preview", headers=headers, files=_csv_upload(SAMPLE_CSV)
    )
    assert preview.status_code == 403

    search = await crm_client.get("/api/v1/contacts?q=ravi", headers=headers)
    assert search.status_code == 403

    history = await crm_client.get("/api/v1/contacts/imports", headers=headers)
    assert history.status_code == 403


@pytest.mark.asyncio
async def test_unauthenticated_requests_are_refused(crm_client):
    response = await crm_client.get("/api/v1/contacts/search?q=ravi")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_feature_reports_unavailable_when_not_configured(client, admin_user):
    # No override and CRM_DATABASE_URL is empty in the test environment.
    response = await client.get("/api/v1/contacts?q=ravi", headers=auth_headers(admin_user))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "CONTACTS_NOT_CONFIGURED"


# --- Viewer search exposes only basic fields ----------------------------


@pytest.mark.asyncio
async def test_viewer_search_returns_names_and_found_only(crm_client, viewer_user, admin_user, crm_session):
    await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )

    response = await crm_client.get(
        "/api/v1/contacts/search?q=ravi", headers=auth_headers(viewer_user)
    )
    assert response.status_code == 200
    body = response.json()
    assert body["found"] is True
    assert body["matches"] == [{"name": "Ravi Kumar"}]
    text = response.text
    for forbidden in ("98400", "ravi@kumar.in", "Anna Salai", "33ABCDE", "C-001", "Kumar Traders"):
        assert forbidden not in text


@pytest.mark.asyncio
async def test_viewer_not_found_status(crm_client, viewer_user):
    response = await crm_client.get(
        "/api/v1/contacts/search?q=nobody", headers=auth_headers(viewer_user)
    )
    assert response.json() == {"found": False, "matches": []}


@pytest.mark.asyncio
async def test_search_treats_percent_and_underscore_literally(crm_client, viewer_user, admin_user):
    await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )
    response = await crm_client.get(
        "/api/v1/contacts/search?q=%25%25", headers=auth_headers(viewer_user)
    )
    assert response.status_code == 200
    assert response.json()["found"] is False


@pytest.mark.asyncio
async def test_search_needs_two_characters(crm_client, viewer_user):
    response = await crm_client.get("/api/v1/contacts/search?q=a", headers=auth_headers(viewer_user))
    assert response.status_code == 400


# --- Preview writes nothing and reports the analysis --------------------


@pytest.mark.asyncio
async def test_preview_reports_validation_and_writes_nothing(crm_client, admin_user, crm_session):
    response = await crm_client.post(
        "/api/v1/contacts/imports/preview",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["mapping"]["name"] == "Customer Name"
    assert body["mapping"]["phone"] == "Mobile"
    totals = body["totals"]
    assert totals["records"] == 6
    assert totals["valid"] == 2
    assert totals["newRecords"] == 2
    assert totals["duplicatesInFile"] == 1
    assert totals["rejected"] == 3
    reasons = " | ".join(r["reason"] for r in body["sampleRejected"])
    assert "Missing customer name" in reasons
    assert "Invalid email" in reasons
    assert "Invalid phone" in reasons
    assert await _count(crm_session) == 0


# --- Import modes and duplicates ----------------------------------------


@pytest.mark.asyncio
async def test_add_new_then_reupload_is_idempotent(crm_client, admin_user, crm_session):
    first = await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )
    assert first.status_code == 201
    assert first.json()["inserted"] == 2
    assert await _count(crm_session) == 2

    second = await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )
    result = second.json()
    assert result["inserted"] == 0
    assert result["skippedDuplicates"] == 3  # two already present + one in-file repeat
    assert result["rejected"] == 3
    assert await _count(crm_session) == 2


@pytest.mark.asyncio
async def test_update_existing_fills_blanks_and_never_deletes(crm_client, admin_user, crm_session):
    await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )
    update_csv = "\n".join(
        [
            HEADER,
            "Ravi Kumar,Kumar Traders Pvt,98400 12345,,,,",  # matches by phone
            "New Person,,9000000001,,,,",  # not in database
        ]
    )
    response = await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(update_csv),
        data={"mode": "UPDATE_EXISTING"},
    )
    result = response.json()
    assert result["updated"] == 1
    assert result["inserted"] == 0
    assert result["skippedNew"] == 1
    assert await _count(crm_session) == 2

    detail = await crm_client.get(
        "/api/v1/contacts?q=ravi", headers=auth_headers(admin_user)
    )
    item = detail.json()["items"][0]
    assert item["company"] == "Kumar Traders Pvt"  # non-empty incoming value overwrites
    assert item["customerRef"] == "C-001"  # blank in the update row, so kept
    assert item["address"] == "12 Anna Salai"  # blank in the update row, so kept
    assert item["gst"] == "33ABCDE1234F1Z5"


@pytest.mark.asyncio
async def test_add_and_update_does_both(crm_client, admin_user, crm_session):
    await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )
    mixed = "\n".join([HEADER, "Priya Shah,Shah Textiles,9841012345,,,,", "Asha New,,9100000002,,,,"])
    response = await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(mixed),
        data={"mode": "ADD_AND_UPDATE"},
    )
    result = response.json()
    assert result["inserted"] == 1
    assert result["updated"] == 1
    assert await _count(crm_session) == 3


@pytest.mark.asyncio
async def test_unknown_mode_is_refused(crm_client, admin_user):
    response = await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "DELETE_EVERYTHING"},
    )
    assert response.status_code == 400


# --- File handling -------------------------------------------------------


@pytest.mark.asyncio
async def test_xlsx_with_blank_rows_and_numeric_phone(crm_client, admin_user, crm_session):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Clients"
    sheet.append([])  # a blank first row, which must be skipped
    sheet.append(["Client Name", "Phone", "Email"])
    sheet.append(["Anil Mehta", 9876543210, "anil@mehta.co"])  # phone stored as a number
    sheet.append([])
    sheet.append(["Sunita Rao", 9123456789, None])
    buffer = io.BytesIO()
    workbook.save(buffer)

    response = await crm_client.post(
        "/api/v1/contacts/imports/preview",
        headers=auth_headers(admin_user),
        files={"file": ("clients.xlsx", buffer.getvalue(), "application/octet-stream")},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["sheetName"] == "Clients"
    assert body["totals"]["valid"] == 2
    phones = {row["phone"] for row in body["sampleValid"]}
    assert phones == {"9876543210", "9123456789"}


@pytest.mark.asyncio
async def test_old_xls_and_macro_files_are_refused(crm_client, admin_user):
    for name in ("legacy.xls", "macros.xlsm", "notes.txt"):
        response = await crm_client.post(
            "/api/v1/contacts/imports/preview",
            headers=auth_headers(admin_user),
            files={"file": (name, b"not really a spreadsheet", "application/octet-stream")},
        )
        assert response.status_code == 400, name


@pytest.mark.asyncio
async def test_fake_xlsx_is_refused(crm_client, admin_user):
    response = await crm_client.post(
        "/api/v1/contacts/imports/preview",
        headers=auth_headers(admin_user),
        files={"file": ("fake.xlsx", b"this is plain text", "application/octet-stream")},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_file_without_a_name_column_asks_for_mapping(crm_client, admin_user):
    response = await crm_client.post(
        "/api/v1/contacts/imports/preview",
        headers=auth_headers(admin_user),
        files=_csv_upload("Colour,Shape\nRed,Round\n"),
    )
    assert response.status_code == 400
    assert "mapping" in response.json()["error"]["message"].lower()


@pytest.mark.asyncio
async def test_manual_mapping_overrides_detection(crm_client, admin_user):
    csv_text = "Who,Firm\nRavi Kumar,Kumar Traders\n"
    response = await crm_client.post(
        "/api/v1/contacts/imports/preview",
        headers=auth_headers(admin_user),
        files=_csv_upload(csv_text),
        data={"mapping": '{"name": "Who", "company": "Firm"}'},
    )
    assert response.status_code == 200
    assert response.json()["totals"]["valid"] == 1


# --- Admin search and history --------------------------------------------


@pytest.mark.asyncio
async def test_admin_search_paginates_and_history_records_import(crm_client, admin_user):
    await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )
    page = await crm_client.get(
        "/api/v1/contacts?page=1&size=1", headers=auth_headers(admin_user)
    )
    body = page.json()
    assert body["total"] == 2
    assert len(body["items"]) == 1

    history = await crm_client.get("/api/v1/contacts/imports", headers=auth_headers(admin_user))
    batches = history.json()
    assert len(batches) == 1
    assert batches[0]["fileName"] == "contacts.csv"
    assert batches[0]["inserted"] == 2
    assert batches[0]["rejected"] == 3
    assert batches[0]["createdBy"] == admin_user.username


@pytest.mark.asyncio
async def test_admin_search_by_phone_digits(crm_client, admin_user):
    await crm_client.post(
        "/api/v1/contacts/imports",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
        data={"mode": "ADD_NEW"},
    )
    response = await crm_client.get(
        "/api/v1/contacts?q=98410%2012", headers=auth_headers(admin_user)
    )
    names = [item["name"] for item in response.json()["items"]]
    assert names == ["Priya Shah"]


@pytest.mark.asyncio
async def test_oversize_upload_is_refused(crm_client, admin_user, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CRM_IMPORT_MAX_BYTES", 50)
    response = await crm_client.post(
        "/api/v1/contacts/imports/preview",
        headers=auth_headers(admin_user),
        files=_csv_upload(SAMPLE_CSV),
    )
    assert response.status_code == 400
    assert "larger than" in response.json()["error"]["message"]
