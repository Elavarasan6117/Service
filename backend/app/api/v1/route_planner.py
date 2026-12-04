"""Customer Route Planner endpoints.

Read access follows VIEW. Anything that creates, changes or calculates a route
needs ROUTE_PLAN_WRITE, because each calculation spends routing quota. Deleting
a route needs ROUTE_PLAN_DELETE, which only ADMIN holds.
"""

from __future__ import annotations

import math
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import ConfigDep, DbSession, require
from app.core.enums import Permission
from app.core.errors import NotFoundError, ValidationError
from app.models.customer import Customer
from app.models.route_planner import PlannedRoute
from app.models.user import User
from app.schemas.route_planner import (
    ConnectionCheckIn,
    ConnectionCheckOut,
    ConnectionPreviewOut,
    ConnectionPreviewSuggestionOut,
    ConnectionSuggestionOut,
    EndpointOut,
    InsertionPreviewIn,
    LegOut,
    RouteDraftIn,
    RouteListItemOut,
    RouteListPage,
    RouteOut,
    RoutePreviewOut,
    RouteRulesOut,
    RouteSaveIn,
    RouteStatusIn,
    RouteSummaryOut,
    SkippedRouteOut,
    StopOut,
    WaypointOut,
)
from app.schemas.route_planner import EndpointIn, StopIn, WaypointIn
from app.providers.openrouteservice import get_openrouteservice
from app.services.route_planner import (
    DraftSpec,
    EndpointSpec,
    RouteVersionConflictError,
    RoutePlannerService,
    StopSpec,
    WaypointSpec,
)

router = APIRouter(prefix="/route-planner", tags=["route-planner"])


# ----------------------------------------------------------------------
# Mapping helpers
# ----------------------------------------------------------------------


def _endpoint_spec(payload) -> EndpointSpec:
    return EndpointSpec(
        kind=payload.kind,
        customer_id=payload.customer_id,
        warehouse_id=payload.warehouse_id,
        service_location_id=payload.service_location_id,
        label=payload.label,
        latitude=payload.latitude,
        longitude=payload.longitude,
    )


def _draft_spec(payload: RouteDraftIn) -> DraftSpec:
    return DraftSpec(
        route_name=payload.route_name.strip(),
        description=payload.description,
        route_type=payload.route_type,
        start=_endpoint_spec(payload.start),
        end=_endpoint_spec(payload.end),
        stops=[
            StopSpec("SERVICE_LOCATION", s.service_location_id) if s.service_location_id
            else StopSpec("CUSTOMER", s.customer_id)
            for s in payload.stops
        ],
        waypoints=[
            WaypointSpec(w.from_ref, w.to_ref, w.latitude, w.longitude)
            for w in payload.waypoints
        ],
    )


def _endpoint_out(side: str, route: PlannedRoute) -> EndpointOut:
    return EndpointOut(
        kind=getattr(route, f"{side}_kind"),
        customer_id=getattr(route, f"{side}_customer_id"),
        warehouse_id=getattr(route, f"{side}_warehouse_id"),
        service_location_id=getattr(route, f"{side}_service_location_id"),
        label=getattr(route, f"{side}_label"),
        latitude=float(getattr(route, f"{side}_latitude")),
        longitude=float(getattr(route, f"{side}_longitude")),
    )


def _km(meters: int | None) -> float:
    return round((meters or 0) / 1000, 2)


def _minutes(seconds: int | None) -> int:
    return int(math.ceil((seconds or 0) / 60))


async def _route_out(
    service: RoutePlannerService, route: PlannedRoute, warnings: list[str] | None = None
) -> RouteOut:
    customer_names = await service.customer_names([s.customer_id for s in route.stops if s.customer_id])
    service_names = await service.service_location_names(
        [s.service_location_id for s in route.stops if s.service_location_id]
    )
    stops = []
    for stop in route.stops:
        if stop.service_location_id is not None:
            location = service_names.get(stop.service_location_id)
            stops.append(
                StopOut(
                    position=stop.position,
                    customer_id=None,
                    service_location_id=stop.service_location_id,
                    stop_kind="SERVICE_LOCATION",
                    customer_code=location.service_code if location else None,
                    customer_name=location.location_name if location else "Service location",
                    address=location.address if location else None,
                    latitude=float(stop.latitude),
                    longitude=float(stop.longitude),
                )
            )
            continue
        customer = customer_names.get(stop.customer_id)
        stops.append(
            StopOut(
                position=stop.position,
                customer_id=stop.customer_id,
                stop_kind="CUSTOMER",
                customer_code=customer.customer_code if customer else None,
                customer_name=customer.customer_name if customer else "Customer",
                address=(customer.formatted_address or customer.address) if customer else None,
                latitude=float(stop.latitude),
                longitude=float(stop.longitude),
            )
        )
    return RouteOut(
        id=route.id,
        route_code=route.route_code,
        route_name=route.route_name,
        description=route.description,
        route_type=route.route_type,
        status=route.status,
        start=_endpoint_out("start", route),
        end=_endpoint_out("end", route),
        stops=stops,
        waypoints=[WaypointOut(**_camel_keys(w)) for w in (route.waypoints or [])],
        legs=[LegOut(**_camel_keys(leg)) for leg in (route.legs or [])],
        geometry=route.geometry,
        total_distance_meters=route.total_distance_meters or 0,
        total_distance_km=_km(route.total_distance_meters),
        total_duration_seconds=route.total_duration_seconds or 0,
        estimated_duration_minutes=_minutes(route.total_duration_seconds),
        created_by_label=route.created_by_label,
        created_at=route.created_at,
        updated_by_label=route.updated_by_label,
        updated_at=route.updated_at,
        calculated_at=route.calculated_at,
        version=route.version,
        warnings=warnings or [],
    )


def _camel_keys(item: dict[str, Any]) -> dict[str, Any]:
    """Stored JSON uses camelCase keys already; pydantic wants the field names."""
    mapping = {
        "fromRef": "from_ref",
        "toRef": "to_ref",
        "distanceMeters": "distance_meters",
        "durationSeconds": "duration_seconds",
    }
    return {mapping.get(k, k): v for k, v in item.items()}


def _list_item(route: PlannedRoute) -> RouteListItemOut:
    return RouteListItemOut(
        id=route.id,
        route_code=route.route_code,
        route_name=route.route_name,
        start_label=route.start_label,
        end_label=route.end_label,
        stop_count=len(route.stops),
        total_distance_meters=route.total_distance_meters,
        total_duration_seconds=route.total_duration_seconds,
        status=route.status,
        version=route.version,
        updated_by_label=route.updated_by_label,
        updated_at=route.updated_at,
    )


def _rules(values: dict[str, int]) -> RouteRulesOut:
    return RouteRulesOut(
        max_stop_distance_meters=values["stop_distance"],
        max_additional_distance_meters=values["additional"],
        max_stops=values["stops"],
        max_duration_minutes=values["duration"],
    )


# ----------------------------------------------------------------------
# Reads
# ----------------------------------------------------------------------


@router.get("/status")
async def planner_status(user: User = Depends(require(Permission.VIEW))) -> dict[str, bool]:
    """Whether road routing is configured, so the editor can explain a setup gap before a save fails."""
    return {"roadRoutingConfigured": get_openrouteservice().configured}


@router.get("/routes/summary", response_model=RouteSummaryOut)
async def route_summary(
    session: DbSession,
    user: User = Depends(require(Permission.VIEW)),
) -> RouteSummaryOut:
    service = RoutePlannerService(session)
    data = await service.summary()
    return RouteSummaryOut(
        total_routes=data["total_routes"],
        enabled_routes=data["enabled_routes"],
        disabled_routes=data["disabled_routes"],
        customers_assigned=data["customers_assigned"],
        total_distance_meters=data["total_distance_meters"],
        total_distance_km=_km(data["total_distance_meters"]),
        recently_updated=[_list_item(r) for r in data["recently_updated"]],
    )


@router.get("/routes", response_model=RouteListPage)
async def list_routes(
    session: DbSession,
    user: User = Depends(require(Permission.VIEW)),
    q: str | None = Query(None, max_length=120),
    status_filter: str | None = Query(None, alias="status", pattern="^(ENABLED|DISABLED)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
) -> RouteListPage:
    service = RoutePlannerService(session)
    rows, total = await service.list_routes(
        q=q, status=status_filter, page=page, page_size=page_size
    )
    return RouteListPage(
        items=[_list_item(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/routes/enabled", response_model=list[RouteOut])
async def list_enabled_routes(
    session: DbSession,
    user: User = Depends(require(Permission.VIEW)),
) -> list[RouteOut]:
    """Every ENABLED route with its geometry, for drawing the map. Capped to keep the response bounded."""
    service = RoutePlannerService(session)
    routes = await service.list_enabled(limit=100)
    return [await _route_out(service, route) for route in routes]


@router.get("/routes/{route_id}", response_model=RouteOut)
async def get_route(
    route_id: uuid.UUID,
    session: DbSession,
    user: User = Depends(require(Permission.VIEW)),
) -> RouteOut:
    service = RoutePlannerService(session)
    route = await service.get_route(route_id)
    return await _route_out(service, route)


# ----------------------------------------------------------------------
# Calculation (no save)
# ----------------------------------------------------------------------


@router.post("/routes/preview", response_model=RoutePreviewOut)
async def preview_route(
    payload: RouteSaveIn,
    session: DbSession,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> RoutePreviewOut:
    """Calculate the road route for a draft without saving it."""
    service = RoutePlannerService(session)
    preview = await service.preview(_draft_spec(payload))
    route_view = _draft_view(preview.draft, preview.points, preview.calculation)
    return RoutePreviewOut(draft=_draft_payload_from_spec(preview.draft), route=route_view)


@router.post("/routes/{route_id}/insertion-preview", response_model=RoutePreviewOut)
async def insertion_preview(
    route_id: uuid.UUID,
    payload: InsertionPreviewIn,
    session: DbSession,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> RoutePreviewOut:
    """Show the route with one customer inserted. Nothing is saved until the user confirms."""
    service = RoutePlannerService(session)
    route = await service.get_route(route_id)
    if route.version != payload.version:
        raise RouteVersionConflictError()
    preview = await service.insertion_preview(route, payload.customer_id, payload.position)
    route_view = _draft_view(preview.draft, preview.points, preview.calculation)
    return RoutePreviewOut(draft=_draft_payload_from_spec(preview.draft), route=route_view)


def _draft_view(draft: DraftSpec, points, calculation) -> RouteOut:
    """A RouteOut for a calculated draft that has not been saved."""
    stops = [
        StopOut(
            position=index + 1,
            customer_id=p.customer_id,
            service_location_id=p.service_location_id,
            stop_kind=p.kind or "CUSTOMER",
            customer_code=p.customer_code,
            customer_name=p.label,
            address=p.address,
            latitude=p.latitude,
            longitude=p.longitude,
        )
        for index, p in enumerate(points[1:-1])
    ]
    start, end = points[0], points[-1]

    def endpoint(p, spec) -> EndpointOut:
        return EndpointOut(
            kind=p.kind or spec.kind,
            customer_id=p.customer_id,
            warehouse_id=p.warehouse_id,
            service_location_id=p.service_location_id,
            label=p.label,
            latitude=p.latitude,
            longitude=p.longitude,
        )

    return RouteOut(
        route_name=draft.route_name,
        description=draft.description,
        route_type=draft.route_type,
        start=endpoint(start, draft.start),
        end=endpoint(end, draft.end),
        stops=stops,
        waypoints=[WaypointOut(**_camel_keys(w)) for w in calculation.waypoints],
        legs=[LegOut(**_camel_keys(leg)) for leg in calculation.legs],
        geometry=calculation.geometry,
        total_distance_meters=calculation.total_distance_meters,
        total_distance_km=_km(calculation.total_distance_meters),
        total_duration_seconds=calculation.total_duration_seconds,
        estimated_duration_minutes=_minutes(calculation.total_duration_seconds),
        warnings=calculation.warnings,
    )


def _draft_payload_from_spec(draft: DraftSpec) -> RouteDraftIn:
    def endpoint(spec: EndpointSpec) -> EndpointIn:
        return EndpointIn(
            kind=spec.kind,
            customer_id=spec.customer_id,
            warehouse_id=spec.warehouse_id,
            service_location_id=spec.service_location_id,
            label=spec.label,
            latitude=spec.latitude,
            longitude=spec.longitude,
        )

    return RouteDraftIn(
        route_name=draft.route_name,
        description=draft.description,
        route_type=draft.route_type,
        start=endpoint(draft.start),
        end=endpoint(draft.end),
        stops=[
            StopIn(customer_id=spec.id) if spec.kind == "CUSTOMER" else StopIn(service_location_id=spec.id)
            for spec in draft.stops
        ],
        waypoints=[
            WaypointIn(from_ref=w.from_ref, to_ref=w.to_ref, latitude=w.latitude, longitude=w.longitude)
            for w in draft.waypoints
        ],
    )


# ----------------------------------------------------------------------
# Writes
# ----------------------------------------------------------------------


@router.post("/routes", response_model=RouteOut, status_code=status.HTTP_201_CREATED)
async def create_route(
    payload: RouteSaveIn,
    session: DbSession,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> RouteOut:
    service = RoutePlannerService(session)
    route, warnings = await service.create(_draft_spec(payload), user)
    return await _route_out(service, route, warnings)


@router.patch("/routes/{route_id}", response_model=RouteOut)
async def update_route(
    route_id: uuid.UUID,
    payload: RouteSaveIn,
    session: DbSession,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> RouteOut:
    if payload.version is None:
        raise ValidationError("Saving changes requires the route version you loaded.")
    service = RoutePlannerService(session)
    route = await service.get_route(route_id)
    route, warnings = await service.update(route, _draft_spec(payload), payload.version, user)
    return await _route_out(service, route, warnings)


@router.post("/routes/{route_id}/status", response_model=RouteOut)
async def set_route_status(
    route_id: uuid.UUID,
    payload: RouteStatusIn,
    session: DbSession,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> RouteOut:
    service = RoutePlannerService(session)
    route = await service.get_route(route_id)
    route = await service.set_status(route, payload.enabled, payload.version, user)
    return await _route_out(service, route)


@router.post("/routes/{route_id}/duplicate", response_model=RouteOut, status_code=status.HTTP_201_CREATED)
async def duplicate_route(
    route_id: uuid.UUID,
    session: DbSession,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> RouteOut:
    service = RoutePlannerService(session)
    source = await service.get_route(route_id)
    copy = await service.duplicate(source, user)
    return await _route_out(service, copy)


@router.delete("/routes/{route_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_route(
    route_id: uuid.UUID,
    session: DbSession,
    user: User = Depends(require(Permission.ROUTE_PLAN_DELETE)),
) -> Response:
    service = RoutePlannerService(session)
    route = await service.get_route(route_id)
    await service.delete(route, user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ----------------------------------------------------------------------
# New-customer connection checks
# ----------------------------------------------------------------------


@router.post("/connection-check", response_model=ConnectionCheckOut)
async def connection_check(
    payload: ConnectionCheckIn,
    session: DbSession,
    config: ConfigDep,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> ConnectionCheckOut:
    """Find enabled routes a customer (or map point) could join. Never modifies a route."""
    service = RoutePlannerService(session, config=config)
    if payload.customer_id is not None:
        customer = await session.get(Customer, payload.customer_id)
        if customer is None:
            raise NotFoundError("Customer not found.")
        if customer.latitude is None or customer.longitude is None:
            raise ValidationError("This customer has no map coordinates yet.")
        point = (float(customer.latitude), float(customer.longitude))
        customer_id = customer.id
    else:
        point = (payload.latitude, payload.longitude)
        customer_id = None

    result = await service.connection_check(point, customer_id=customer_id)
    return ConnectionCheckOut(
        suggestions=[ConnectionSuggestionOut(**_camel_keys_snake(s)) for s in result["suggestions"]],
        evaluated_routes=result["evaluatedRoutes"],
        enabled_routes=result["enabledRoutes"],
        skipped_routes=[SkippedRouteOut(route_name=s["routeName"], reason=s["reason"]) for s in result["skippedRoutes"]],
        message=result["message"],
        rules=_rules(
            {
                "stop_distance": result["rules"]["maxStopDistanceMeters"],
                "additional": result["rules"]["maxAdditionalDistanceMeters"],
                "stops": result["rules"]["maxStops"],
                "duration": result["rules"]["maxDurationMinutes"],
            }
        ),
    )


@router.post("/connection-preview", response_model=ConnectionPreviewOut)
async def connection_preview(
    payload: ConnectionCheckIn,
    session: DbSession,
    config: ConfigDep,
    user: User = Depends(require(Permission.ROUTE_PLAN_WRITE)),
) -> ConnectionPreviewOut:
    """Preview-only: road routes a new customer could join. Nothing is saved or modified."""
    service = RoutePlannerService(session, config=config)
    if payload.customer_id is not None:
        customer = await session.get(Customer, payload.customer_id)
        if customer is None:
            raise NotFoundError("Customer not found.")
        if customer.latitude is None or customer.longitude is None:
            raise ValidationError("This customer has no map coordinates yet.")
        point = (float(customer.latitude), float(customer.longitude))
        customer_id = customer.id
    else:
        point = (payload.latitude, payload.longitude)
        customer_id = None
    result = await service.connection_preview(point, customer_id=customer_id)
    previews = [
        ConnectionPreviewSuggestionOut(**_camel_keys_snake(item)) for item in result["previews"]
    ]
    return ConnectionPreviewOut(
        candidate=result["candidate"],
        previews=previews,
        message=result["message"],
        evaluated_routes=result["evaluatedRoutes"],
        enabled_routes=result["enabledRoutes"],
    )


def _camel_keys_snake(item: dict[str, Any]) -> dict[str, Any]:
    """Convert the service's camelCase suggestion dict to the snake_case model fields."""
    def snake(name: str) -> str:
        return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()

    return {snake(k): v for k, v in item.items()}
