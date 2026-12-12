"""Customer Directory: permissions, connecting a file, search, profiles, replace-on-sync.

Runs against a separate SQLite file that stands in for the directory database,
so no serviceability data is touched.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.crm.db import get_contacts_db
from app.crm.models import ContactsBase, CustomerRecord
from tests.conftest import auth_headers

HEADER = "Customer Name,Company Name,Mobile,Email,Address,Customer Code"

SAMPLE_CSV = "\n".join(
    [
        HEADER,
        "Ravi Kumar,Kumar Traders,+91 98400 12345,ravi@kumar.in,12 Anna Salai,C-001",
        "Priya Shah,,9841012345,PRIYA@shah.in,,",
        ",No Name Co,9800000000,x@y.com,,",  # no name: rejected
        "Bad Mail,,9800000001,not-an-email,,",  # kept as typed, not rejected
        "Priya Shah,,9841012345,PRIYA@shah.in,,",  # identical to an earlier row: collapsed
        "Ravi Kumar,Kumar Foods,9000000002,,,C-002",  # same name, other company: kept
    ]
)


@pytest_asyncio.fixture
async def crm_session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'directory.db'}")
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


def _csv_file(text: str, name: str = "customers.csv"):
    return {"file": (name, text.encode("utf-8"), "text/csv")}


async def _connect_csv(client, user, text: str, name: str = "customers.csv", **data):
    return await client.post(
        "/api/v1/contacts/source",
        headers=auth_headers(user),
        files=_csv_file(text, name),
        data=data,
    )


async def _search(client, user, q: str):
    return await client.get("/api/v1/contacts/search", headers=auth_headers(user), params={"q": q})


async def _record_count(session) -> int:
    return (await session.execute(select(func.count()).select_from(CustomerRecord))).scalar_one()


# --- Permissions and availability ------------------------------------------


@pytest.mark.asyncio
async def test_viewer_can_search_and_open_profiles_but_not_manage(crm_client, viewer_user, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    headers = auth_headers(viewer_user)

    assert (await crm_client.get("/api/v1/contacts/status", headers=headers)).status_code == 200
    search = await _search(crm_client, viewer_user, "priya")
    assert search.status_code == 200
    profile = await crm_client.get(
        f"/api/v1/contacts/{search.json()['items'][0]['id']}", headers=headers
    )
    assert profile.status_code == 200

    assert (await crm_client.get("/api/v1/contacts/source", headers=headers)).status_code == 403
    assert (await _connect_csv(crm_client, viewer_user, SAMPLE_CSV)).status_code == 403
    assert (await crm_client.post("/api/v1/contacts/source/sync", headers=headers)).status_code == 403
    patched = await crm_client.patch(
        "/api/v1/contacts/source", headers=headers, json={"syncIntervalMinutes": 60}
    )
    assert patched.status_code == 403


@pytest.mark.asyncio
async def test_unauthenticated_requests_are_refused(crm_client):
    response = await crm_client.get("/api/v1/contacts/search?q=ravi")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_feature_reports_unavailable_when_not_configured(client, admin_user):
    # No override, and CRM_DATABASE_URL is empty in the test environment.
    response = await client.get("/api/v1/contacts/status", headers=auth_headers(admin_user))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "CONTACTS_NOT_CONFIGURED"


# --- Connecting a file -----------------------------------------------------


@pytest.mark.asyncio
async def test_connect_file_syncs_and_reports_the_outcome(crm_client, admin_user):
    response = await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    assert response.status_code == 201, response.text

    sync = response.json()["sync"]
    assert sync["recordCount"] == 4
    assert sync["rejected"] == 1
    assert sync["duplicatesCollapsed"] == 1

    status = response.json()["status"]
    assert status["state"] == "OK"
    assert status["kind"] == "UPLOAD"
    assert status["sourceLabel"] == "customers.csv"
    assert status["canRefresh"] is False
    assert status["lastSyncedAt"] is not None


@pytest.mark.asyncio
async def test_check_shows_the_plan_and_saves_nothing(crm_client, admin_user, crm_session):
    response = await crm_client.post(
        "/api/v1/contacts/source/check",
        headers=auth_headers(admin_user),
        files=_csv_file(SAMPLE_CSV),
    )
    assert response.status_code == 200, response.text
    totals = response.json()["totals"]
    assert totals["valid"] == 4
    assert totals["rejected"] == 1
    assert totals["duplicatesCollapsed"] == 1
    assert await _record_count(crm_session) == 0

    status = await crm_client.get("/api/v1/contacts/status", headers=auth_headers(admin_user))
    assert status.json()["connected"] is False


@pytest.mark.asyncio
async def test_reconnecting_replaces_the_directory_without_duplicates(crm_client, admin_user, crm_session):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    assert await _record_count(crm_session) == 4

    updated = "\n".join(
        [
            HEADER,
            "Priya Shah,Shah Stores,9841012345,PRIYA@shah.in,,",
            "New Person,,9000000001,,,",
        ]
    )
    await _connect_csv(crm_client, admin_user, updated)
    await _connect_csv(crm_client, admin_user, updated)  # same file again: still no duplicates
    assert await _record_count(crm_session) == 2

    assert (await _search(crm_client, admin_user, "ravi")).json()["items"] == []
    shah = (await _search(crm_client, admin_user, "shah")).json()["items"]
    assert [(i["name"], i["company"]) for i in shah] == [("Priya Shah", "Shah Stores")]
    assert len((await _search(crm_client, admin_user, "new person")).json()["items"]) == 1


@pytest.mark.asyncio
async def test_empty_sync_keeps_the_last_good_data_and_records_the_error(crm_client, admin_user, crm_session):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)

    blank = "Customer Name,Company Name\n,Only a company\n"
    response = await _connect_csv(crm_client, admin_user, blank, name="blank.csv")
    assert response.status_code == 400
    assert "left unchanged" in response.json()["error"]["message"]

    status = (await crm_client.get("/api/v1/contacts/source", headers=auth_headers(admin_user))).json()
    assert status["state"] == "ERROR"
    assert "left unchanged" in status["lastError"]
    assert status["recordCount"] == 4
    assert await _record_count(crm_session) == 4
    assert len((await _search(crm_client, admin_user, "ravi")).json()["items"]) == 2


@pytest.mark.asyncio
async def test_failed_connect_does_not_replace_a_working_connection(crm_client, admin_user, crm_session):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    response = await _connect_csv(crm_client, admin_user, "Other,Thing\n1,2\n", name="other.csv")
    assert response.status_code == 400
    assert await _record_count(crm_session) == 4


@pytest.mark.asyncio
async def test_missing_name_column_asks_for_a_mapping_then_accepts_one(crm_client, admin_user):
    text = "Client Ref,Mobile\nA1,9800000000\n"
    refused = await _connect_csv(crm_client, admin_user, text)
    assert refused.status_code == 400
    assert "customer name column" in refused.json()["error"]["message"]

    accepted = await _connect_csv(crm_client, admin_user, text, mapping='{"name": "Client Ref"}')
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["sync"]["recordCount"] == 1


@pytest.mark.asyncio
async def test_mapping_to_a_missing_column_is_explained(crm_client, admin_user):
    response = await _connect_csv(crm_client, admin_user, SAMPLE_CSV, mapping='{"name": "Nope"}')
    assert response.status_code == 400
    assert "is not in the sheet any more" in response.json()["error"]["message"]


@pytest.mark.asyncio
async def test_old_xls_macro_and_fake_xlsx_are_refused(crm_client, admin_user):
    old = await _connect_csv(crm_client, admin_user, SAMPLE_CSV, name="old.xls")
    assert old.status_code == 400

    macro = await _connect_csv(crm_client, admin_user, SAMPLE_CSV, name="macro.xlsm")
    assert macro.status_code == 400

    fake = await crm_client.post(
        "/api/v1/contacts/source",
        headers=auth_headers(admin_user),
        files={"file": ("fake.xlsx", b"not really a workbook", "application/octet-stream")},
    )
    assert fake.status_code == 400


@pytest.mark.asyncio
async def test_empty_and_oversize_files_are_refused(crm_client, admin_user, monkeypatch):
    empty = await _connect_csv(crm_client, admin_user, "", name="empty.csv")
    assert empty.status_code == 400
    assert "empty" in empty.json()["error"]["message"]

    monkeypatch.setattr(settings, "CRM_IMPORT_MAX_BYTES", 50)
    big = await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    assert big.status_code == 400
    assert "larger than" in big.json()["error"]["message"]


@pytest.mark.asyncio
async def test_connect_needs_a_file_or_a_link_but_not_both(crm_client, admin_user):
    nothing = await crm_client.post("/api/v1/contacts/source", headers=auth_headers(admin_user))
    assert nothing.status_code == 400
    assert "Choose an Excel or CSV file" in nothing.json()["error"]["message"]

    both = await crm_client.post(
        "/api/v1/contacts/source",
        headers=auth_headers(admin_user),
        files=_csv_file(SAMPLE_CSV),
        data={"url": "https://docs.google.com/spreadsheets/d/abc/edit"},
    )
    assert both.status_code == 400


@pytest.mark.asyncio
async def test_uploaded_file_cannot_be_refreshed_or_scheduled(crm_client, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    headers = auth_headers(admin_user)

    refresh = await crm_client.post("/api/v1/contacts/source/sync", headers=headers)
    assert refresh.status_code == 400
    assert "upload a new file" in refresh.json()["error"]["message"]

    interval = await crm_client.patch("/api/v1/contacts/source", headers=headers, json={"syncIntervalMinutes": 60})
    assert interval.status_code == 400


# --- Search ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_ignores_case_extra_spaces_and_partial_names(crm_client, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)

    spaced = (await _search(crm_client, admin_user, "  RAVI    kumar  ")).json()["items"]
    assert [i["name"] for i in spaced] == ["Ravi Kumar", "Ravi Kumar"]

    partial = (await _search(crm_client, admin_user, "shah")).json()["items"]
    assert [i["name"] for i in partial] == ["Priya Shah"]

    out_of_order = (await _search(crm_client, admin_user, "traders kumar")).json()["items"]
    assert [i["company"] for i in out_of_order] == ["Kumar Traders"]


@pytest.mark.asyncio
async def test_suggestions_expose_only_name_company_and_customer_id(crm_client, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    items = (await _search(crm_client, admin_user, "ravi")).json()["items"]
    assert items
    for item in items:
        assert set(item) == {"id", "name", "company", "customerRef"}
        assert "9840" not in str(item) and "@" not in str(item)


@pytest.mark.asyncio
async def test_same_name_rows_are_all_offered_for_selection(crm_client, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    items = (await _search(crm_client, admin_user, "ravi kumar")).json()["items"]
    assert len({i["id"] for i in items}) == 2
    assert {i["company"] for i in items} == {"Kumar Traders", "Kumar Foods"}


@pytest.mark.asyncio
async def test_search_needs_two_characters(crm_client, admin_user):
    response = await _search(crm_client, admin_user, "r")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_wildcard_characters_are_literal(crm_client, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    assert (await _search(crm_client, admin_user, "%%")).json()["items"] == []
    assert (await _search(crm_client, admin_user, "ra_i")).json()["items"] == []


# --- Profiles --------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_shows_every_column_in_sheet_order_and_only_that_customer(crm_client, viewer_user, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    found = (await _search(crm_client, viewer_user, "priya")).json()["items"]
    response = await crm_client.get(f"/api/v1/contacts/{found[0]['id']}", headers=auth_headers(viewer_user))
    assert response.status_code == 200

    profile = response.json()
    assert set(profile) == {"id", "name", "company", "customerRef", "fields", "syncedAt"}
    assert [f["label"] for f in profile["fields"]] == [
        "Customer Name",
        "Company Name",
        "Mobile",
        "Email",
        "Address",
        "Customer Code",
    ]
    values = {f["label"]: f["value"] for f in profile["fields"]}
    assert values["Customer Name"] == "Priya Shah"
    assert values["Company Name"] == ""  # blank cells come back blank, not missing
    assert "Ravi" not in response.text and "Kumar" not in response.text


@pytest.mark.asyncio
async def test_unknown_or_malformed_profile_id_is_not_found(crm_client, admin_user):
    await _connect_csv(crm_client, admin_user, SAMPLE_CSV)
    headers = auth_headers(admin_user)
    malformed = await crm_client.get("/api/v1/contacts/not-a-uuid", headers=headers)
    assert malformed.status_code == 404
    missing = await crm_client.get(f"/api/v1/contacts/{uuid.uuid4()}", headers=headers)
    assert missing.status_code == 404
