"""Customer Directory: live Excel search, exact matching, permissions and storage.

The Excel sheet is served from a stub so these tests make no network calls. The
directory database is a SQLite file, so no serviceability data is touched.
"""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.crm.db import get_contacts_db
from app.crm.models import ContactsBase
from tests.conftest import auth_headers
from tests.test_contacts_links import _serve, _xlsx

SHEET_URL = "https://docs.google.com/spreadsheets/d/SHEET1/edit#gid=0"
EXPORT_PREFIX = "https://docs.google.com/spreadsheets/d/SHEET1/export"


def _ok_xlsx(csv_bytes: bytes) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=_xlsx(csv_bytes))

HEADER = "Customer Name,Company Name,Mobile,Email,Customer Code"

SAMPLE_CSV = "\n".join(
    [
        HEADER,
        "Ravi Kumar,Kumar Traders,9840012345,ravi@kumar.in,C-001",
        "Ravi Kumar,Kumar Foods,9000000002,,C-002",
        "Priya Shah,,9841012345,,",
        ",No Name Co,9800000000,,",  # no name: never a result
        "Bad Mail,,9800000001,not-an-email,",  # kept as typed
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


def _sheet(monkeypatch, csv_text: str) -> None:
    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(csv_text.encode("utf-8"))})


async def _connect(client, user, monkeypatch, csv_text: str = SAMPLE_CSV, **data):
    _sheet(monkeypatch, csv_text)
    return await client.post(
        "/api/v1/contacts/source", headers=auth_headers(user), data={"url": SHEET_URL, **data}
    )


async def _search(client, user, q: str):
    return await client.get("/api/v1/contacts/search", headers=auth_headers(user), params={"q": q})


async def _names(client, user, q: str) -> list[str]:
    response = await _search(client, user, q)
    assert response.status_code == 200, response.text
    return [item["name"] for item in response.json()["items"]]


# --- Permissions and availability ------------------------------------------


@pytest.mark.asyncio
async def test_viewer_searches_and_views_but_cannot_connect(crm_client, viewer_user, admin_user, monkeypatch):
    assert (await _connect(crm_client, admin_user, monkeypatch)).status_code == 201
    headers = auth_headers(viewer_user)

    assert (await crm_client.get("/api/v1/contacts/status", headers=headers)).json() == {"connected": True}
    assert await _names(crm_client, viewer_user, "priya") == ["Priya Shah"]

    assert (await crm_client.get("/api/v1/contacts/source", headers=headers)).status_code == 403
    assert (await _connect(crm_client, viewer_user, monkeypatch)).status_code == 403
    tested = await crm_client.post("/api/v1/contacts/source/test", headers=headers, data={"url": SHEET_URL})
    assert tested.status_code == 403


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


# --- Connection --------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_saves_only_the_link_and_never_returns_it(crm_client, admin_user, monkeypatch):
    response = await _connect(crm_client, admin_user, monkeypatch)
    assert response.status_code == 201, response.text
    assert response.json()["connected"] is True
    assert response.json()["sourceLabel"] == "Linked spreadsheet (docs.google.com)"
    assert "SHEET1" not in response.text
    assert "/spreadsheets/" not in response.text

    status = await crm_client.get("/api/v1/contacts/source", headers=auth_headers(admin_user))
    assert "SHEET1" not in status.text


@pytest.mark.asyncio
async def test_test_connection_reports_what_it_found_and_saves_nothing(crm_client, admin_user, monkeypatch):
    _sheet(monkeypatch, SAMPLE_CSV)
    response = await crm_client.post(
        "/api/v1/contacts/source/test", headers=auth_headers(admin_user), data={"url": SHEET_URL}
    )
    assert response.status_code == 200, response.text
    assert response.json()["totals"] == {"rows": 5, "customers": 4, "skipped": 1}
    assert response.json()["mapping"]["name"] == "Customer Name"

    status = await crm_client.get("/api/v1/contacts/status", headers=auth_headers(admin_user))
    assert status.json()["connected"] is False


@pytest.mark.asyncio
async def test_missing_name_column_asks_for_a_mapping_then_accepts_one(crm_client, admin_user, monkeypatch):
    text = "Client Ref,Mobile\nA1,9800000000\n"
    refused = await _connect(crm_client, admin_user, monkeypatch, csv_text=text)
    assert refused.status_code == 502
    assert "customer name column" in refused.json()["error"]["message"]

    accepted = await _connect(crm_client, admin_user, monkeypatch, csv_text=text, mapping='{"name": "Client Ref"}')
    assert accepted.status_code == 201, accepted.text
    assert await _names(crm_client, admin_user, "a1") == ["A1"]


@pytest.mark.asyncio
async def test_saving_an_unreadable_link_keeps_the_working_one(crm_client, admin_user, monkeypatch):
    assert (await _connect(crm_client, admin_user, monkeypatch)).status_code == 201

    _serve(monkeypatch, {EXPORT_PREFIX: _ok_xlsx(b"x")})  # not a valid workbook
    failed = await crm_client.post(
        "/api/v1/contacts/source", headers=auth_headers(admin_user), data={"url": SHEET_URL}
    )
    assert failed.status_code == 502
    assert failed.json()["error"]["code"] == "EXCEL_CONNECTION_FAILED"

    _sheet(monkeypatch, SAMPLE_CSV)
    assert await _names(crm_client, admin_user, "priya") == ["Priya Shah"]


@pytest.mark.asyncio
async def test_unsupported_hosts_are_refused_before_any_download(crm_client, admin_user):
    response = await crm_client.post(
        "/api/v1/contacts/source/test",
        headers=auth_headers(admin_user),
        data={"url": "https://example.com/customers.xlsx"},
    )
    assert response.status_code == 400
    assert "Google Sheets, OneDrive and SharePoint" in response.json()["error"]["message"]


# --- Live search -------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_ignores_case_extra_spaces_and_partial_names(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    assert await _names(crm_client, admin_user, "  RAVI    kumar  ") == ["Ravi Kumar", "Ravi Kumar"]
    assert await _names(crm_client, admin_user, "priya") == ["Priya Shah"]
    traders = (await _search(crm_client, admin_user, "traders kumar")).json()["items"]
    assert [i["company"] for i in traders] == ["Kumar Traders"]


@pytest.mark.asyncio
async def test_exact_matches_are_listed_before_partial_matches(crm_client, admin_user, monkeypatch):
    text = "Customer Name,Company Name\nRavi Kumar Foods,\nRavi,\n"
    await _connect(crm_client, admin_user, monkeypatch, csv_text=text)
    assert await _names(crm_client, admin_user, "ravi") == ["Ravi", "Ravi Kumar Foods"]


@pytest.mark.asyncio
async def test_same_name_rows_are_all_listed_so_the_user_chooses(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    items = (await _search(crm_client, admin_user, "ravi kumar")).json()["items"]
    assert len({i["line"] for i in items}) == 2
    assert {i["company"] for i in items} == {"Kumar Traders", "Kumar Foods"}


@pytest.mark.asyncio
async def test_no_match_says_so(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    body = (await _search(crm_client, admin_user, "zzz unknown")).json()
    assert body == {"found": False, "total": 0, "items": [], "truncated": False}


@pytest.mark.asyncio
async def test_results_are_capped_and_say_they_were_capped(crm_client, admin_user, monkeypatch):
    rows = "\n".join(f"Acme {i:03d},Acme Group" for i in range(30))
    await _connect(crm_client, admin_user, monkeypatch, csv_text=f"Customer Name,Company Name\n{rows}\n")
    body = (await _search(crm_client, admin_user, "acme")).json()
    assert body["total"] == 30
    assert len(body["items"]) == 25
    assert body["truncated"] is True


@pytest.mark.asyncio
async def test_search_needs_two_characters(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    response = await _search(crm_client, admin_user, "r")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_search_reads_the_latest_sheet_every_time(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    assert await _names(crm_client, admin_user, "new person") == []

    updated = SAMPLE_CSV + "\nNew Person,,9000000001,,\n"
    _sheet(monkeypatch, updated)  # the sheet changed; no sync step exists
    assert await _names(crm_client, admin_user, "new person") == ["New Person"]


@pytest.mark.asyncio
async def test_search_fails_clearly_when_the_sheet_cannot_be_read(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    _serve(monkeypatch, {EXPORT_PREFIX: httpx.Response(403)})
    response = await _search(crm_client, admin_user, "ravi")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "EXCEL_CONNECTION_FAILED"
    assert "Anyone with the link" in response.json()["error"]["message"]
    assert "items" not in response.json()


@pytest.mark.asyncio
async def test_search_before_a_sheet_is_connected_is_refused(crm_client, admin_user):
    response = await _search(crm_client, admin_user, "ravi")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "EXCEL_NOT_CONNECTED"


# --- One customer's details --------------------------------------------------


@pytest.mark.asyncio
async def test_selected_customer_shows_every_column_and_blanks_come_back_blank(
    crm_client, viewer_user, admin_user, monkeypatch
):
    await _connect(crm_client, admin_user, monkeypatch)
    found = (await _search(crm_client, viewer_user, "priya")).json()["items"][0]
    response = await crm_client.get(
        "/api/v1/contacts/record",
        headers=auth_headers(viewer_user),
        params={"line": found["line"], "name": found["name"], "company": found["company"] or ""},
    )
    assert response.status_code == 200, response.text
    profile = response.json()
    assert [f["label"] for f in profile["fields"]] == [
        "Customer Name",
        "Company Name",
        "Mobile",
        "Email",
        "Customer Code",
    ]
    values = {f["label"]: f["value"] for f in profile["fields"]}
    assert values["Customer Name"] == "Priya Shah"
    assert values["Company Name"] == ""
    assert "Ravi" not in response.text and "Kumar" not in response.text


@pytest.mark.asyncio
async def test_record_is_refused_when_the_customer_changed_in_the_sheet(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    found = (await _search(crm_client, admin_user, "priya")).json()["items"][0]

    _sheet(monkeypatch, SAMPLE_CSV.replace("Priya Shah", "Someone Else"))
    response = await crm_client.get(
        "/api/v1/contacts/record",
        headers=auth_headers(admin_user),
        params={"line": found["line"], "name": "Priya Shah"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CUSTOMER_CHANGED"


# --- Storage -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_the_connection_is_stored_never_customer_rows(crm_client, crm_session, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    await _names(crm_client, admin_user, "ravi")
    await _names(crm_client, admin_user, "priya")

    assert set(ContactsBase.metadata.tables) == {"crm_connection"}
    tables = (
        await crm_session.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))
    ).scalars().all()
    assert "crm_connection" in tables
    assert "crm_customer_records" not in tables
    assert "crm_contacts" not in tables


# --- Permissions for the Admin test --------------------------------------------


@pytest.mark.asyncio
async def test_admin_status_lists_sheet_and_detected_columns(crm_client, admin_user, monkeypatch):
    await _connect(crm_client, admin_user, monkeypatch)
    body = (await crm_client.get("/api/v1/contacts/source", headers=auth_headers(admin_user))).json()
    assert body["state"] == "OK"
    assert body["sheetName"] == "Customers"
    assert body["columnMapping"]["name"] == "Customer Name"
    assert body["connectedAt"] is not None


# --- Map location from the sheet -------------------------------------------------


COORD_CSV = "\n".join(
    [
        "Customer Name,Company Name,Customer Code,Latitude,Longitude",
        "Apollo Tyres 2,Apollo,C-900,13.0214375,80.1756875",
        "Blank Coords,,C-901,,",
        "Out Of Range,,C-902,95.0,80.0",
        "Placeholder,,C-903,0,0",
    ]
)


@pytest.mark.asyncio
async def test_record_returns_valid_sheet_coordinates_only(crm_client, admin_user, viewer_user, monkeypatch):
    assert (await _connect(crm_client, admin_user, monkeypatch, COORD_CSV)).status_code == 201
    headers = auth_headers(viewer_user)

    async def record(name: str, line: int, company: str | None = "Apollo"):
        params = {"line": line, "name": name}
        if company is not None:
            params["company"] = company
        return (await crm_client.get("/api/v1/contacts/record", headers=headers, params=params)).json()

    good = await record("Apollo Tyres 2", 2)
    assert good["coordinates"] == {"latitude": 13.0214375, "longitude": 80.1756875}

    assert (await record("Blank Coords", 3, None))["coordinates"] is None
    assert (await record("Out Of Range", 4, None))["coordinates"] is None
    assert (await record("Placeholder", 5, None))["coordinates"] is None


@pytest.mark.asyncio
async def test_record_refuses_a_different_customer_id_for_the_same_name(crm_client, admin_user, viewer_user, monkeypatch):
    assert (await _connect(crm_client, admin_user, monkeypatch, COORD_CSV)).status_code == 201
    response = await crm_client.get(
        "/api/v1/contacts/record",
        headers=auth_headers(viewer_user),
        params={"line": 2, "name": "Apollo Tyres 2", "company": "Apollo", "customer_ref": "C-999"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CUSTOMER_CHANGED"


@pytest.mark.asyncio
async def test_database_query_error_returns_503_with_cors_header(crm_client, crm_session, admin_user, monkeypatch):
    # Example: the contacts table is missing. Before this fix the error escaped as
    # a bare 500 with no CORS header, and the browser showed a CORS error instead.
    from sqlalchemy.exc import ProgrammingError

    async def _missing_table(*args, **kwargs):
        raise ProgrammingError("SELECT 1", {}, Exception("Table 'crm_connection' doesn't exist"))

    monkeypatch.setattr(crm_session, "get", _missing_table)
    response = await crm_client.get(
        "/api/v1/contacts/source",
        headers={**auth_headers(admin_user), "Origin": "http://localhost:5173"},
    )
    assert response.status_code == 503, response.text
    body = response.json()["error"]
    assert body["code"] == "CONTACTS_DATABASE_ERROR"
    assert body["requestId"]
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


@pytest.mark.asyncio
async def test_connection_failure_returns_503_unavailable(crm_client, crm_session, admin_user, monkeypatch):
    from sqlalchemy.exc import OperationalError

    async def _refused(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("Connection refused"))

    monkeypatch.setattr(crm_session, "get", _refused)
    response = await crm_client.get("/api/v1/contacts/source", headers=auth_headers(admin_user))
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "CONTACTS_DATABASE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_unexpected_error_returns_json_500_with_request_id(crm_client, admin_user, monkeypatch):
    # An unexpected exception must still leave as the standard JSON envelope
    # (the CORS layer adds its headers to it), with a request id for the logs.
    from app.crm import source

    async def _boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(source, "read_connected", _boom)
    response = await crm_client.get(
        "/api/v1/contacts/search?q=ravi", headers=auth_headers(admin_user)
    )
    assert response.status_code == 500
    body = response.json()["error"]
    assert body["code"] == "INTERNAL_ERROR"
    assert body["requestId"]
    assert response.headers["X-Request-ID"] == body["requestId"]


@pytest.mark.asyncio
async def test_liveness_check_keeps_queries_working_after_a_pooled_connection_dies(tmp_path):
    # Smoke test only: SQLite does not reproduce the MySQL "TCPTransport closed"
    # failure, so this checks that the checkout check works with a real pool.
    from sqlalchemy import text as sql_text

    from app.crm.db import _attach_liveness_check

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pool.db'}")
    _attach_liveness_check(engine)
    try:
        async with engine.connect() as conn:
            await conn.execute(sql_text("SELECT 1"))
            raw = (await conn.get_raw_connection()).driver_connection
        await raw.close()  # the connection is now dead but still in the pool

        async with engine.connect() as conn:
            result = await conn.execute(sql_text("SELECT 2"))
            assert result.scalar_one() == 2
    finally:
        await engine.dispose()
