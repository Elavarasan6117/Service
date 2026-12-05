"""Customer Route Planner tests.

Road routing is replaced by a deterministic fake whose distances are a fixed
multiple of straight-line distance. The fake is internally consistent (the
matrix and the directions segments agree), so insertion maths can be asserted
exactly. The OpenRouteService client itself is tested separately against an
httpx MockTransport, which exercises its real request and response handling.
"""

from __future__ import annotations

from decimal import Decimal

import json

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.config import AppConfig
from app.models.customer import Customer
from app.models.route_planner import PlannedRouteHistory
from app.providers.base import Coordinate
from app.providers.openrouteservice import (
    DirectionsResult,
    MatrixResult,
    OpenRouteServiceClient,
    set_openrouteservice,
)
from app.services.route_planner import haversine_meters
from tests.conftest import auth_headers

ROAD_FACTOR = 1.3


class FakeORS:
    """Road distance = 1.3 x straight line. Durations at 10 m/s."""

    name = "fake-ors"
    configured = True

    def __init__(self) -> None:
        self.directions_calls = 0
        self.matrix_calls = 0

    async def directions(self, points: list[Coordinate]) -> DirectionsResult:
        self.directions_calls += 1
        segments = []
        for a, b in zip(points, points[1:]):
            d = round(ROAD_FACTOR * haversine_meters(a.as_pair(), b.as_pair()))
            segments.append((d, round(d / 10)))
        return DirectionsResult(
            distance_meters=sum(s[0] for s in segments),
            duration_seconds=sum(s[1] for s in segments),
            segments=tuple(segments),
            geometry="fake_geometry",
        )

    async def matrix(self, points: list[Coordinate]) -> MatrixResult:
        self.matrix_calls += 1
        n = len(points)
        distances = [
            [
                0 if i == j else round(ROAD_FACTOR * haversine_meters(points[i].as_pair(), points[j].as_pair()))
                for j in range(n)
            ]
            for i in range(n)
        ]
        durations = [[round(d / 10) for d in row] for row in distances]
        return MatrixResult(distances=distances, durations=durations)

    async def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def fake_ors():
    fake = FakeORS()
    set_openrouteservice(fake)
    yield fake
    set_openrouteservice(None)


# Points on one east-west line, so the road order is predictable.
A = (13.000, 80.200)   # start customer
B = (13.000, 80.210)
C = (13.000, 80.220)
X = (13.0005, 80.215)  # new customer, sits between B and C
FAR = (13.200, 80.400)  # new customer far outside every rule
WAREHOUSE_POINT = (13.010, 80.220)


async def _customer(session, code: str, name: str, point: tuple[float, float]) -> Customer:
    customer = Customer(
        customer_code=code,
        customer_name=name,
        address=f"{name} address, Chennai",
        city="Chennai",
        latitude=Decimal(str(point[0])),
        longitude=Decimal(str(point[1])),
    )
    session.add(customer)
    await session.commit()
    return customer


@pytest_asyncio.fixture
async def customers(session):
    return {
        "A": await _customer(session, "RP-A", "Alpha Foods", A),
        "B": await _customer(session, "RP-B", "Bravo Stores", B),
        "C": await _customer(session, "RP-C", "Charlie Mart", C),
        "X": await _customer(session, "RP-X", "Xray Traders", X),
        "FAR": await _customer(session, "RP-FAR", "Far Away Ltd", FAR),
    }


def _endpoint_customer(customer: Customer) -> dict:
    return {"kind": "CUSTOMER", "customerId": str(customer.id)}


def _endpoint_warehouse(warehouse) -> dict:
    return {"kind": "WAREHOUSE", "warehouseId": str(warehouse.id)}


def _draft(name: str, start: dict, end: dict, stops: list, waypoints: list | None = None) -> dict:
    return {
        "routeName": name,
        "description": "Test route",
        "routeType": "CUSTOMER_ROUTE",
        "start": start,
        "end": end,
        "stops": [{"customerId": str(c.id)} for c in stops],
        "waypoints": waypoints or [],
    }


async def _create(client, user, draft: dict):
    return await client.post("/api/v1/route-planner/routes", json=draft, headers=auth_headers(user))


# ----------------------------------------------------------------------
# 1-4. Create, reload, edit, order
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_route_calculates_road_legs_and_keeps_stop_order(client, ops_user, customers, warehouse):
    draft = _draft(
        "North loop",
        _endpoint_customer(customers["A"]),
        _endpoint_warehouse(warehouse),
        [customers["C"], customers["B"]],  # deliberately not alphabetical
    )
    response = await _create(client, ops_user, draft)
    assert response.status_code == 201, response.text
    body = response.json()

    assert body["routeCode"].startswith("PR-")
    assert body["status"] == "ENABLED"
    assert body["version"] == 1
    assert [s["customerName"] for s in body["stops"]] == ["Charlie Mart", "Bravo Stores"]
    assert [s["position"] for s in body["stops"]] == [1, 2]
    assert len(body["legs"]) == 3  # start -> C -> B -> end
    assert body["totalDistanceMeters"] == sum(leg["distanceMeters"] for leg in body["legs"])
    assert body["totalDistanceKm"] == round(body["totalDistanceMeters"] / 1000, 2)
    assert body["geometry"] == "fake_geometry"
    assert body["createdByLabel"].endswith("(ops)")


@pytest.mark.asyncio
async def test_saved_route_reloads_identically(client, ops_user, customers, warehouse):
    created = (await _create(client, ops_user, _draft(
        "Reload me", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"]]
    ))).json()
    loaded = await client.get(f"/api/v1/route-planner/routes/{created['id']}", headers=auth_headers(ops_user))
    assert loaded.status_code == 200
    assert loaded.json()["legs"] == created["legs"]
    assert loaded.json()["stops"] == created["stops"]


@pytest.mark.asyncio
async def test_update_requires_the_version_that_was_loaded(client, ops_user, customers, warehouse, session):
    created = (await _create(client, ops_user, _draft(
        "Versioned", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"]]
    ))).json()
    url = f"/api/v1/route-planner/routes/{created['id']}"
    edit = _draft("Versioned", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse),
                  [customers["B"], customers["C"]])

    stale = await client.patch(url, json={**edit, "version": 99}, headers=auth_headers(ops_user))
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "ROUTE_VERSION_CONFLICT"

    ok = await client.patch(url, json={**edit, "version": 1}, headers=auth_headers(ops_user))
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2
    assert len(ok.json()["stops"]) == 2

    actions = (await session.execute(
        select(PlannedRouteHistory.action)
        .where(PlannedRouteHistory.route_code == created["routeCode"])
        .order_by(PlannedRouteHistory.created_at)
    )).scalars().all()
    assert sorted(actions) == ["CREATED", "UPDATED"]


@pytest.mark.asyncio
async def test_reorder_add_and_remove_stops_on_save(client, ops_user, customers, warehouse, session):
    created = (await _create(client, ops_user, _draft(
        "Reorder", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse),
        [customers["B"], customers["C"]],
    ))).json()
    url = f"/api/v1/route-planner/routes/{created['id']}"
    reordered = _draft("Reorder", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse),
                       [customers["C"], customers["X"]])  # B removed, X added, C moved first
    response = await client.patch(url, json={**reordered, "version": 1}, headers=auth_headers(ops_user))
    assert response.status_code == 200, response.text
    names = [s["customerName"] for s in response.json()["stops"]]
    assert names == ["Charlie Mart", "Xray Traders"]


# ----------------------------------------------------------------------
# 5. Manual waypoints
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_waypoint_is_kept_while_its_leg_exists_and_reported_when_dropped(client, ops_user, customers, warehouse):
    waypoint = {"fromRef": "START", "toRef": str(customers["B"].id), "latitude": 13.002, "longitude": 80.205}
    created = (await _create(client, ops_user, _draft(
        "Waypoints", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse),
        [customers["B"], customers["C"]], waypoints=[waypoint],
    ))).json()
    assert created["waypoints"] == [{"fromRef": "START", "toRef": str(customers["B"].id),
                                     "latitude": 13.002, "longitude": 80.205}]
    assert created["warnings"] == []

    # Remove B: the START -> B leg no longer exists, so the waypoint is dropped and reported.
    url = f"/api/v1/route-planner/routes/{created['id']}"
    edit = _draft("Waypoints", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse),
                  [customers["C"]], waypoints=[waypoint])
    response = await client.patch(url, json={**edit, "version": 1}, headers=auth_headers(ops_user))
    assert response.status_code == 200, response.text
    assert response.json()["waypoints"] == []
    assert any("waypoint" in w for w in response.json()["warnings"])


# ----------------------------------------------------------------------
# 6. Enable / disable, duplicate, delete
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enable_disable_toggles_status_without_deleting(client, ops_user, customers, warehouse):
    created = (await _create(client, ops_user, _draft(
        "Toggle", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"]]
    ))).json()
    url = f"/api/v1/route-planner/routes/{created['id']}/status"

    disabled = await client.post(url, json={"enabled": False, "version": 1}, headers=auth_headers(ops_user))
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "DISABLED"
    assert disabled.json()["version"] == 2
    # Still retrievable, with its stop order and geometry intact.
    kept = await client.get(f"/api/v1/route-planner/routes/{created['id']}", headers=auth_headers(ops_user))
    assert kept.json()["stops"][0]["customerName"] == "Bravo Stores"
    assert kept.json()["geometry"] == "fake_geometry"


@pytest.mark.asyncio
async def test_duplicate_creates_disabled_copy_without_recalculating(client, ops_user, customers, warehouse, fake_ors):
    created = (await _create(client, ops_user, _draft(
        "Original", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"]]
    ))).json()
    calls_before = fake_ors.directions_calls
    response = await client.post(
        f"/api/v1/route-planner/routes/{created['id']}/duplicate", headers=auth_headers(ops_user)
    )
    assert response.status_code == 201, response.text
    copy = response.json()
    assert copy["id"] != created["id"]
    assert copy["routeName"] == "Copy of Original"
    assert copy["status"] == "DISABLED"
    assert copy["legs"] == created["legs"]
    assert fake_ors.directions_calls == calls_before  # no provider call for a duplicate


@pytest.mark.asyncio
async def test_delete_is_restricted_to_admin_and_leaves_history(client, ops_user, admin_user, customers, warehouse, session):
    created = (await _create(client, ops_user, _draft(
        "Doomed", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"]]
    ))).json()
    url = f"/api/v1/route-planner/routes/{created['id']}"

    forbidden = await client.delete(url, headers=auth_headers(ops_user))
    assert forbidden.status_code == 403

    deleted = await client.delete(url, headers=auth_headers(admin_user))
    assert deleted.status_code == 204
    assert (await client.get(url, headers=auth_headers(admin_user))).status_code == 404

    rows = (await session.execute(
        select(PlannedRouteHistory.action).where(PlannedRouteHistory.route_code == created["routeCode"])
    )).scalars().all()
    assert sorted(rows) == ["CREATED", "DELETED"]


# ----------------------------------------------------------------------
# 7. Permissions and configuration
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_view_only_user_can_read_but_not_write(client, viewer_user, ops_user, customers, warehouse):
    created = (await _create(client, ops_user, _draft(
        "Visible", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"]]
    ))).json()
    read = await client.get("/api/v1/route-planner/routes", headers=auth_headers(viewer_user))
    assert read.status_code == 200
    assert read.json()["total"] == 1

    write = await _create(client, viewer_user, _draft(
        "Nope", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), []
    ))
    assert write.status_code == 403
    assert created["routeCode"].startswith("PR-")


@pytest.mark.asyncio
async def test_stop_limit_is_enforced_from_admin_configuration(client, ops_user, session, customers, warehouse):
    await session.execute(
        update(AppConfig).where(AppConfig.key == "ROUTE_PLANNER_MAX_STOPS").values(value="2")
    )
    await session.commit()
    response = await _create(client, ops_user, _draft(
        "Too many", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse),
        [customers["B"], customers["C"], customers["X"]],
    ))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "ROUTE_RULE_VIOLATION"


@pytest.mark.asyncio
async def test_missing_routing_key_fails_loudly_and_saves_nothing(client, ops_user, customers, warehouse, session):
    set_openrouteservice(OpenRouteServiceClient(api_key=""))
    response = await _create(client, ops_user, _draft(
        "No key", _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"]]
    ))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ROUTE_PROVIDER_NOT_CONFIGURED"
    listing = await client.get("/api/v1/route-planner/routes", headers=auth_headers(ops_user))
    assert listing.json()["total"] == 0


# ----------------------------------------------------------------------
# 8-10. Connection checks and insertion
# ----------------------------------------------------------------------


async def _enabled_route(client, user, customers, warehouse, name="North loop") -> dict:
    return (await _create(client, user, _draft(
        name, _endpoint_customer(customers["A"]), _endpoint_warehouse(warehouse), [customers["B"], customers["C"]]
    ))).json()


@pytest.mark.asyncio
async def test_connection_check_suggests_the_correct_insertion_position(client, ops_user, customers, warehouse):
    route = await _enabled_route(client, ops_user, customers, warehouse)
    response = await client.post(
        "/api/v1/route-planner/connection-check",
        json={"customerId": str(customers["X"].id)},
        headers=auth_headers(ops_user),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["suggestions"]) == 1
    suggestion = body["suggestions"][0]
    assert suggestion["routeId"] == route["id"]
    # X sits between B (stop 1) and C (stop 2), so it belongs at position 2.
    assert suggestion["suggestedInsertPosition"] == 2
    assert suggestion["insertAfterLabel"] == "Bravo Stores"
    assert suggestion["insertBeforeLabel"] == "Charlie Mart"
    assert suggestion["additionalDistanceMeters"] < 200
    assert suggestion["updatedTotalDistanceMeters"] == route["totalDistanceMeters"] + suggestion["additionalDistanceMeters"]
    assert body["message"] is None


@pytest.mark.asyncio
async def test_connection_check_reports_no_suitable_route_without_forcing_one(client, ops_user, customers, warehouse):
    await _enabled_route(client, ops_user, customers, warehouse)
    response = await client.post(
        "/api/v1/route-planner/connection-check",
        json={"customerId": str(customers["FAR"].id)},
        headers=auth_headers(ops_user),
    )
    body = response.json()
    assert body["suggestions"] == []
    assert body["message"] == "No suitable existing route found for this customer."


@pytest.mark.asyncio
async def test_disabled_routes_are_excluded_from_connection_suggestions(client, ops_user, customers, warehouse):
    route = await _enabled_route(client, ops_user, customers, warehouse)
    check = {"customerId": str(customers["X"].id)}
    assert len((await client.post("/api/v1/route-planner/connection-check", json=check,
                                  headers=auth_headers(ops_user))).json()["suggestions"]) == 1

    await client.post(f"/api/v1/route-planner/routes/{route['id']}/status",
                      json={"enabled": False, "version": 1}, headers=auth_headers(ops_user))
    body = (await client.post("/api/v1/route-planner/connection-check", json=check,
                              headers=auth_headers(ops_user))).json()
    assert body["suggestions"] == []
    assert body["enabledRoutes"] == 0
    assert body["message"] == "No suitable existing route found for this customer."


@pytest.mark.asyncio
async def test_customer_already_on_route_is_not_suggested_for_it(client, ops_user, customers, warehouse):
    await _enabled_route(client, ops_user, customers, warehouse)
    body = (await client.post(
        "/api/v1/route-planner/connection-check",
        json={"customerId": str(customers["B"].id)},
        headers=auth_headers(ops_user),
    )).json()
    assert body["suggestions"] == []
    assert any("already on this route" in s["reason"] for s in body["skippedRoutes"])


@pytest.mark.asyncio
async def test_insertion_preview_is_not_saved_until_confirmed(client, ops_user, customers, warehouse):
    route = await _enabled_route(client, ops_user, customers, warehouse)
    url = f"/api/v1/route-planner/routes/{route['id']}"

    preview = await client.post(
        f"{url}/insertion-preview",
        json={"customerId": str(customers["X"].id), "position": 2, "version": 1},
        headers=auth_headers(ops_user),
    )
    assert preview.status_code == 200, preview.text
    previewed = preview.json()
    assert [s["customerName"] for s in previewed["route"]["stops"]] == [
        "Bravo Stores", "Xray Traders", "Charlie Mart",
    ]
    # Nothing was written: the stored route still has two stops and version 1.
    stored = (await client.get(url, headers=auth_headers(ops_user))).json()
    assert len(stored["stops"]) == 2
    assert stored["version"] == 1

    # Confirming means saving the previewed draft as a normal, version-checked update.
    confirm = await client.patch(url, json={**previewed["draft"], "version": 1}, headers=auth_headers(ops_user))
    assert confirm.status_code == 200, confirm.text
    assert len(confirm.json()["stops"]) == 3
    assert confirm.json()["version"] == 2


@pytest.mark.asyncio
async def test_connection_check_requires_a_source(client, ops_user):
    # Request validation returns 400 across this API (see core/errors.py).
    response = await client.post("/api/v1/route-planner/connection-check", json={}, headers=auth_headers(ops_user))
    assert response.status_code == 400


# ----------------------------------------------------------------------
# 11. Dashboard summary and list filtering
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enabled_endpoint_returns_only_enabled_routes_with_geometry(client, ops_user, customers, warehouse):
    keep = await _enabled_route(client, ops_user, customers, warehouse, name="Keep")
    drop = await _enabled_route(client, ops_user, customers, warehouse, name="Drop")
    await client.post(f"/api/v1/route-planner/routes/{drop['id']}/status",
                      json={"enabled": False, "version": 1}, headers=auth_headers(ops_user))
    response = await client.get("/api/v1/route-planner/routes/enabled", headers=auth_headers(ops_user))
    assert response.status_code == 200, response.text
    body = response.json()
    assert [r["id"] for r in body] == [keep["id"]]
    assert body[0]["geometry"] == "fake_geometry"
    assert len(body[0]["stops"]) == 2


@pytest.mark.asyncio
async def test_summary_and_filters(client, ops_user, customers, warehouse):
    enabled = await _enabled_route(client, ops_user, customers, warehouse, name="Enabled one")
    disabled = await _enabled_route(client, ops_user, customers, warehouse, name="Disabled one")
    await client.post(f"/api/v1/route-planner/routes/{disabled['id']}/status",
                      json={"enabled": False, "version": 1}, headers=auth_headers(ops_user))

    summary = (await client.get("/api/v1/route-planner/routes/summary", headers=auth_headers(ops_user))).json()
    assert summary["totalRoutes"] == 2
    assert summary["enabledRoutes"] == 1
    assert summary["disabledRoutes"] == 1
    assert summary["customersAssigned"] == 2
    assert {r["routeName"] for r in summary["recentlyUpdated"]} == {"Enabled one", "Disabled one"}

    only_enabled = (await client.get("/api/v1/route-planner/routes?status=ENABLED",
                                     headers=auth_headers(ops_user))).json()
    assert [r["routeName"] for r in only_enabled["items"]] == ["Enabled one"]

    search = (await client.get("/api/v1/route-planner/routes?q=disabled",
                               headers=auth_headers(ops_user))).json()
    assert [r["id"] for r in search["items"]] == [disabled["id"]]
    assert enabled["id"] != disabled["id"]


# ----------------------------------------------------------------------
# OpenRouteService client: request/response handling against a mock transport
# ----------------------------------------------------------------------


def _ors_client(handler) -> OpenRouteServiceClient:
    transport = httpx.MockTransport(handler)
    return OpenRouteServiceClient(
        api_key="test-key",
        base_url="https://ors.example",
        client=httpx.AsyncClient(transport=transport),
    )


@pytest.mark.asyncio
async def test_ors_directions_parses_segments_and_sends_lng_lat_order():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = request.read().decode()
        return httpx.Response(200, json={"routes": [{
            "summary": {"distance": 1500.4, "duration": 300.2},
            "segments": [{"distance": 1000.0, "duration": 200.0}, {"distance": 500.4, "duration": 100.2}],
            "geometry": "abc",
        }]})

    client = _ors_client(handler)
    result = await client.directions([Coordinate(13.0, 80.2), Coordinate(13.1, 80.3)])
    assert result.distance_meters == 1500
    assert result.duration_seconds == 300
    assert result.segments == ((1000, 200), (500, 100))
    assert result.geometry == "abc"
    assert seen["auth"] == "test-key"
    assert json.loads(seen["body"])["coordinates"] == [[80.2, 13.0], [80.3, 13.1]]  # ORS wants lng,lat
    assert json.loads(seen["body"])["instructions"] is True  # segments (per-leg metrics) need this


@pytest.mark.asyncio
async def test_ors_matrix_keeps_unreachable_pairs_as_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "distances": [[0, 1200.6], [None, 0]],
            "durations": [[0, 90.4], [None, 0]],
        })

    result = await _ors_client(handler).matrix([Coordinate(13.0, 80.2), Coordinate(13.1, 80.3)])
    assert result.distances == [[0, 1201], [None, 0]]
    assert result.durations == [[0, 90], [None, 0]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code, body, expected_code",
    [
        (404, {"error": {"code": 2010, "message": "Could not find routable point"}}, "NO_DRIVING_ROUTE"),
        (403, {"error": {"code": 2003, "message": "quota"}}, "ROUTE_PROVIDER_AUTH_OR_QUOTA"),
        (401, {"error": "bad key"}, "ROUTE_PROVIDER_AUTH_OR_QUOTA"),
        (429, {"error": {"code": 2009, "message": "rate"}}, "ROUTE_PROVIDER_RATE_LIMITED"),
        (400, {"error": {"code": 2001, "message": "bad coordinates"}}, "ROUTE_PROVIDER_INVALID_REQUEST"),
        (500, {}, "ROUTE_PROVIDER_UNAVAILABLE"),
    ],
)
async def test_ors_errors_are_mapped_to_clear_codes(status_code, body, expected_code):
    client = _ors_client(lambda request: httpx.Response(status_code, json=body))
    with pytest.raises(Exception) as info:
        await client.directions([Coordinate(13.0, 80.2), Coordinate(13.1, 80.3)])
    assert getattr(info.value, "code", None) == expected_code


@pytest.mark.asyncio
async def test_ors_responses_are_cached_so_repeat_requests_cost_nothing():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"routes": [{
            "summary": {"distance": 10, "duration": 2}, "segments": [{"distance": 10, "duration": 2}],
            "geometry": "g",
        }]})

    client = _ors_client(handler)
    points = [Coordinate(13.0, 80.2), Coordinate(13.1, 80.3)]
    await client.directions(points)
    await client.directions(points)
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_planner_client_is_isolated_from_serviceability_provider():
    """The planner's client is a separate object from the serviceability provider.

    Guards the rule that an OpenRouteService outage or quota can never change a
    serviceability decision.
    """
    from app.providers.registry import get_routing_provider

    planner = OpenRouteServiceClient(api_key="k")
    assert planner is not get_routing_provider()
    assert planner.name == "openrouteservice"
    assert get_routing_provider().name != "openrouteservice"


@pytest.mark.asyncio
async def test_status_reports_whether_road_routing_is_configured(client, ops_user):
    ok = await client.get("/api/v1/route-planner/status", headers=auth_headers(ops_user))
    assert ok.json() == {"roadRoutingConfigured": True}

    set_openrouteservice(OpenRouteServiceClient(api_key=""))
    missing = await client.get("/api/v1/route-planner/status", headers=auth_headers(ops_user))
    assert missing.json() == {"roadRoutingConfigured": False}


@pytest.mark.asyncio
async def test_pickers_receive_existing_customers_and_warehouses(client, ops_user, customers, warehouse):
    # The editor's customer picker calls GET /customers and its warehouse picker calls GET /warehouses.
    customer_list = await client.get("/api/v1/customers?page_size=25", headers=auth_headers(ops_user))
    assert customer_list.status_code == 200, customer_list.text
    names = {c["customerName"] for c in customer_list.json()["items"]}
    assert {"Alpha Foods", "Bravo Stores", "Charlie Mart"} <= names

    warehouse_list = await client.get("/api/v1/warehouses", headers=auth_headers(ops_user))
    assert warehouse_list.status_code == 200, warehouse_list.text
    assert any(w["warehouseName"] == "Test Warehouse" and w["status"] == "ACTIVE" for w in warehouse_list.json())


@pytest.mark.asyncio
async def test_route_can_start_at_an_existing_service_location(client, ops_user, customers, warehouse, locations):
    from app.core.enums import LocationStatus

    active = await locations.create(13.0005, 80.1995, name="Koyambedu Service Point")
    inactive = await locations.create(13.0, 80.19, name="Retired Point", status=LocationStatus.INACTIVE)

    draft = _draft("From service point", {"kind": "SERVICE_LOCATION", "serviceLocationId": str(active.id)},
                   _endpoint_warehouse(warehouse), [customers["B"]])
    created = await _create(client, ops_user, draft)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["start"]["kind"] == "SERVICE_LOCATION"
    assert body["start"]["label"] == "Koyambedu Service Point"
    assert body["start"]["serviceLocationId"] == str(active.id)

    reloaded = await client.get(f"/api/v1/route-planner/routes/{body['id']}", headers=auth_headers(ops_user))
    assert reloaded.json()["start"]["serviceLocationId"] == str(active.id)

    retired = await _create(client, ops_user, _draft(
        "From retired point", {"kind": "SERVICE_LOCATION", "serviceLocationId": str(inactive.id)},
        _endpoint_warehouse(warehouse), [customers["B"]]))
    assert retired.status_code == 400
    assert "not active" in retired.text


@pytest.mark.asyncio
async def test_service_location_can_be_a_route_stop(client, ops_user, customers, warehouse, locations):
    service = await locations.create(13.0010, 80.2150, name="Ayanavaram Service Point")
    stop_list = [
        {"serviceLocationId": str(service.id)},
        {"customerId": str(customers["C"].id)},
    ]
    draft = {
        "routeName": "Mixed stops",
        "routeType": "CUSTOMER_ROUTE",
        "start": _endpoint_customer(customers["A"]),
        "end": _endpoint_warehouse(warehouse),
        "stops": stop_list,
        "waypoints": [{"fromRef": "SVC:" + str(service.id), "toRef": str(customers["C"].id),
                       "latitude": 13.0012, "longitude": 80.2160}],
    }
    response = await client.post("/api/v1/route-planner/routes", json=draft, headers=auth_headers(ops_user))
    assert response.status_code == 201, response.text
    body = response.json()
    assert [s["stopKind"] for s in body["stops"]] == ["SERVICE_LOCATION", "CUSTOMER"]
    assert body["stops"][0]["customerName"] == "Ayanavaram Service Point"
    assert body["stops"][0]["customerId"] is None
    assert body["waypoints"][0]["fromRef"] == "SVC:" + str(service.id)

    # Both stop kinds survive a reload.
    reloaded = await client.get(f"/api/v1/route-planner/routes/{body['id']}", headers=auth_headers(ops_user))
    assert [s["stopKind"] for s in reloaded.json()["stops"]] == ["SERVICE_LOCATION", "CUSTOMER"]
    assert reloaded.json()["legs"] == body["legs"]


@pytest.mark.asyncio
async def test_connection_preview_shows_road_routes_and_writes_nothing(client, ops_user, customers, warehouse, session):
    from sqlalchemy import func, select as sa_select
    from app.models.route_planner import PlannedRoute as _PR, PlannedRouteHistory as _H, PlannedRouteStop as _S

    route = await _enabled_route(client, ops_user, customers, warehouse, name="Preview route")
    disabled = await _enabled_route(client, ops_user, customers, warehouse, name="Hidden route")
    await client.post(f"/api/v1/route-planner/routes/{disabled['id']}/status",
                      json={"enabled": False, "version": 1}, headers=auth_headers(ops_user))

    async def snapshot():
        routes = (await session.execute(sa_select(_PR.id, _PR.version, _PR.total_distance_meters, _PR.geometry))).all()
        stops = (await session.execute(sa_select(func.count(_S.id)))).scalar_one()
        history = (await session.execute(sa_select(func.count(_H.id)))).scalar_one()
        return sorted(map(tuple, routes), key=str), stops, history

    before = await snapshot()
    response = await client.post(
        "/api/v1/route-planner/connection-preview",
        json={"latitude": X[0], "longitude": X[1]},
        headers=auth_headers(ops_user),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabledRoutes"] == 1  # the disabled route is never considered
    assert len(body["previews"]) == 1
    preview = body["previews"][0]
    assert preview["routeName"] == "Preview route"
    assert preview["suggestedInsertPosition"] == 2
    assert preview["geometry"] == "fake_geometry"
    assert preview["stopOrder"] == ["Bravo Stores", "New customer", "Charlie Mart"]
    assert preview["proposedDistanceMeters"] > preview["existingDistanceMeters"]
    assert preview["additionalDistanceMeters"] == preview["proposedDistanceMeters"] - preview["existingDistanceMeters"]

    # Preview-only: the saved route, its version, its stops and the history are unchanged.
    assert await snapshot() == before
    stored = (await client.get(f"/api/v1/route-planner/routes/{route['id']}", headers=auth_headers(ops_user))).json()
    assert stored["version"] == 1
    assert [s["customerName"] for s in stored["stops"]] == ["Bravo Stores", "Charlie Mart"]


@pytest.mark.asyncio
async def test_connection_preview_reports_no_connection_for_far_points(client, ops_user, customers, warehouse):
    await _enabled_route(client, ops_user, customers, warehouse)
    body = (await client.post("/api/v1/route-planner/connection-preview",
                              json={"latitude": FAR[0], "longitude": FAR[1]},
                              headers=auth_headers(ops_user))).json()
    assert body["previews"] == []
    assert body["message"] == "No suitable connection found with existing enabled routes."


@pytest.mark.asyncio
async def test_admin_can_delete_an_unused_customer_and_others_cannot(client, admin_user, ops_user, session, customers):
    target = customers["FAR"]
    forbidden = await client.delete(f"/api/v1/customers/{target.id}", headers=auth_headers(ops_user))
    assert forbidden.status_code == 403

    deleted = await client.delete(f"/api/v1/customers/{target.id}", headers=auth_headers(admin_user))
    assert deleted.status_code == 204, deleted.text
    gone = await client.get(f"/api/v1/customers/{target.id}", headers=auth_headers(admin_user))
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_customer_on_a_route_cannot_be_deleted(client, admin_user, ops_user, customers, warehouse):
    await _enabled_route(client, ops_user, customers, warehouse)
    response = await client.delete(f"/api/v1/customers/{customers['B'].id}", headers=auth_headers(admin_user))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CUSTOMER_IN_USE"
    still_there = await client.get(f"/api/v1/customers/{customers['B'].id}", headers=auth_headers(admin_user))
    assert still_there.status_code == 200
