"""Customer Route Planner: route lifecycle and new-customer connection checks.

Business rules implemented here (all configurable by an administrator through
app_config; see the ROUTE_PLANNER_* keys):

* A route is an ordered list of existing customers between a start and an end
  endpoint. Each endpoint is independently a customer, a warehouse, a map
  point or an address.
* Every save recalculates the road route on the server. Client-supplied
  distances are never stored.
* A new customer is suggested for an ENABLED route only when all of these hold:
  - the nearest route point is within ROUTE_PLANNER_MAX_STOP_DISTANCE_METERS by road;
  - the cheapest insertion adds no more than ROUTE_PLANNER_MAX_ADDITIONAL_DISTANCE_METERS;
  - the route stays within ROUTE_PLANNER_MAX_STOPS stops and
    ROUTE_PLANNER_MAX_DURATION_MINUTES after the insertion.
* Suggestions never modify a route. Applying one is a separate save that the
  operator confirms, and it is version-checked.

Distances are road distances from OpenRouteService. Straight-line distance is
used only as a cheap prefilter, and only where it is a provably safe bound:
road distance is never shorter than the great-circle distance, so a route whose
closest point is farther than the limit in a straight line cannot qualify.
"""

from __future__ import annotations

import math
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import EntityStatus, LocationStatus
from app.core.errors import AppError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.models.customer import Customer
from app.models.route_planner import (
    ROUTE_STATUS_DISABLED,
    ROUTE_STATUS_ENABLED,
    PlannedRoute,
    PlannedRouteHistory,
    PlannedRouteStop,
)
from app.models.user import User
from app.models.service_location import ServiceLocation
from app.models.warehouse import Warehouse
from app.providers.base import Coordinate
from app.providers.openrouteservice import OpenRouteServiceClient, get_openrouteservice
from app.services.config_service import ConfigService

logger = get_logger(__name__)

KEY_MAX_STOP_DISTANCE = "ROUTE_PLANNER_MAX_STOP_DISTANCE_METERS"
KEY_MAX_ADDITIONAL_DISTANCE = "ROUTE_PLANNER_MAX_ADDITIONAL_DISTANCE_METERS"
KEY_MAX_STOPS = "ROUTE_PLANNER_MAX_STOPS"
KEY_MAX_DURATION_MINUTES = "ROUTE_PLANNER_MAX_DURATION_MINUTES"

START_REF = "START"
END_REF = "END"
MAX_WAYPOINTS = 20
MAX_CANDIDATE_ROUTES = 10
MAX_SUGGESTIONS = 3
MAX_PREVIEW_ROUTES = 3
NEW_CUSTOMER_REF = "NEW"


class RouteVersionConflictError(AppError):
    status_code = 409
    code = "ROUTE_VERSION_CONFLICT"
    message = "This route was changed by someone else. Reload it and apply your changes again."


class RouteRuleViolationError(AppError):
    status_code = 422
    code = "ROUTE_RULE_VIOLATION"
    message = "The route breaks a planner rule."


# ----------------------------------------------------------------------
# Plain data carriers used between the API layer and the service.
# ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    kind: str
    customer_id: uuid.UUID | None
    warehouse_id: uuid.UUID | None
    service_location_id: uuid.UUID | None
    label: str | None
    latitude: float | None
    longitude: float | None


@dataclass(frozen=True, slots=True)
class WaypointSpec:
    from_ref: str
    to_ref: str
    latitude: float
    longitude: float


@dataclass(frozen=True, slots=True)
class StopSpec:
    kind: str  # "CUSTOMER" or "SERVICE_LOCATION"
    id: uuid.UUID


@dataclass(frozen=True, slots=True)
class DraftSpec:
    route_name: str
    description: str | None
    route_type: str
    start: EndpointSpec
    end: EndpointSpec
    stops: list[StopSpec]
    waypoints: list[WaypointSpec]


@dataclass(slots=True)
class _Point:
    ref: str
    label: str
    latitude: float
    longitude: float
    customer_id: uuid.UUID | None = None
    customer_code: str | None = None
    address: str | None = None
    kind: str | None = None
    warehouse_id: uuid.UUID | None = None
    service_location_id: uuid.UUID | None = None


@dataclass(slots=True)
class _Calculation:
    legs: list[dict[str, Any]]
    waypoints: list[dict[str, Any]]
    geometry: str
    total_distance_meters: int
    total_duration_seconds: int
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PreviewResult:
    points: list[_Point]
    calculation: _Calculation
    draft: DraftSpec


# ----------------------------------------------------------------------
# Geometry helpers
# ----------------------------------------------------------------------


def haversine_meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    return 2 * 6_371_000 * math.asin(min(1.0, math.sqrt(h)))


def stop_ref(customer_id: uuid.UUID | None, service_location_id: uuid.UUID | None) -> str:
    """Name a stop inside waypoint references. Customers keep their plain id; service locations get a prefix."""
    if service_location_id is not None:
        return f"SVC:{service_location_id}"
    return str(customer_id)


def stop_key(customer_id: uuid.UUID | None, service_location_id: uuid.UUID | None) -> str:
    if service_location_id is not None:
        return f"SERVICE_LOCATION:{service_location_id}"
    return f"CUSTOMER:{customer_id}"


def _actor_label(user: User) -> str:
    return f"{user.full_name} ({user.username})"


def _new_route_code() -> str:
    return f"PR-{secrets.token_hex(3).upper()}"


def _coord(value: float | Any) -> float:
    return float(value)


# ----------------------------------------------------------------------
# Service
# ----------------------------------------------------------------------


class RoutePlannerService:
    def __init__(
        self,
        session: AsyncSession,
        ors: OpenRouteServiceClient | None = None,
        config: ConfigService | None = None,
    ) -> None:
        self.session = session
        self.ors = ors or get_openrouteservice()
        self.config = config or ConfigService(session)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def get_route(self, route_id: uuid.UUID) -> PlannedRoute:
        # populate_existing refreshes server-generated columns (created_at,
        # updated_at) that are expired after a write. Reading them lazily in an
        # async session would fail, so always re-read the row.
        result = await self.session.execute(
            select(PlannedRoute)
            .where(PlannedRoute.id == route_id)
            .execution_options(populate_existing=True)
        )
        route = result.scalar_one_or_none()
        if route is None:
            raise NotFoundError("Route not found.")
        return route

    async def list_routes(
        self,
        *,
        q: str | None,
        status: str | None,
        page: int,
        page_size: int,
    ) -> tuple[list[PlannedRoute], int]:
        conditions = []
        if q:
            pattern = f"%{q.strip()}%"
            conditions.append(
                or_(
                    PlannedRoute.route_name.ilike(pattern),
                    PlannedRoute.route_code.ilike(pattern),
                    PlannedRoute.start_label.ilike(pattern),
                    PlannedRoute.end_label.ilike(pattern),
                )
            )
        if status:
            conditions.append(PlannedRoute.status == status)
        where = and_(*conditions) if conditions else True
        total = (
            await self.session.execute(
                select(func.count()).select_from(PlannedRoute).where(where)
            )
        ).scalar_one()
        rows = (
            await self.session.execute(
                select(PlannedRoute)
                .where(where)
                .order_by(PlannedRoute.updated_at.desc(), PlannedRoute.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()
        return list(rows), int(total)

    async def list_enabled(self, limit: int) -> list[PlannedRoute]:
        rows = (
            await self.session.execute(
                select(PlannedRoute)
                .where(PlannedRoute.status == ROUTE_STATUS_ENABLED)
                .order_by(PlannedRoute.route_name, PlannedRoute.id)
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)

    async def summary(self, recent_limit: int = 5) -> dict[str, Any]:
        counts = (
            await self.session.execute(
                select(
                    func.count(PlannedRoute.id),
                    func.coalesce(
                        func.sum(case((PlannedRoute.status == ROUTE_STATUS_ENABLED, 1), else_=0)), 0
                    ),
                    func.coalesce(
                        func.sum(case((PlannedRoute.status == ROUTE_STATUS_DISABLED, 1), else_=0)), 0
                    ),
                    func.coalesce(func.sum(PlannedRoute.total_distance_meters), 0),
                )
            )
        ).one()
        customers_assigned = (
            await self.session.execute(
                select(func.count(func.distinct(PlannedRouteStop.customer_id)))
            )
        ).scalar_one()
        recent = (
            await self.session.execute(
                select(PlannedRoute)
                .order_by(PlannedRoute.updated_at.desc(), PlannedRoute.id)
                .limit(recent_limit)
            )
        ).scalars().all()
        return {
            "total_routes": int(counts[0]),
            "enabled_routes": int(counts[1]),
            "disabled_routes": int(counts[2]),
            "customers_assigned": int(customers_assigned),
            "total_distance_meters": int(counts[3]),
            "recently_updated": list(recent),
        }

    async def service_location_names(self, ids: list[uuid.UUID]) -> dict[uuid.UUID, ServiceLocation]:
        if not ids:
            return {}
        rows = (
            await self.session.execute(select(ServiceLocation).where(ServiceLocation.id.in_(ids)))
        ).scalars().all()
        return {loc.id: loc for loc in rows}

    async def customer_names(self, ids: list[uuid.UUID]) -> dict[uuid.UUID, Customer]:
        if not ids:
            return {}
        rows = (
            await self.session.execute(select(Customer).where(Customer.id.in_(ids)))
        ).scalars().all()
        return {c.id: c for c in rows}

    # ------------------------------------------------------------------
    # Resolution and calculation
    # ------------------------------------------------------------------

    async def _resolve_endpoint(self, spec: EndpointSpec, ref: str) -> _Point:
        if spec.kind == "CUSTOMER":
            customer = await self.session.get(Customer, spec.customer_id)
            if customer is None:
                raise ValidationError("Start or end customer does not exist.")
            if customer.latitude is None or customer.longitude is None:
                raise ValidationError(f"{customer.customer_name} has no map coordinates.")
            return _Point(
                ref=ref,
                label=customer.customer_name,
                latitude=_coord(customer.latitude),
                longitude=_coord(customer.longitude),
                customer_id=customer.id,
                customer_code=customer.customer_code,
                address=customer.formatted_address or customer.address,
                kind="CUSTOMER",
            )
        if spec.kind == "WAREHOUSE":
            warehouse = await self.session.get(Warehouse, spec.warehouse_id)
            if warehouse is None or warehouse.status != EntityStatus.ACTIVE:
                raise ValidationError("The selected warehouse is not active.")
            return _Point(
                ref=ref,
                label=warehouse.warehouse_name,
                latitude=_coord(warehouse.latitude),
                longitude=_coord(warehouse.longitude),
                address=warehouse.address,
                kind="WAREHOUSE",
                warehouse_id=warehouse.id,
            )
        if spec.kind == "SERVICE_LOCATION":
            location = await self.session.get(ServiceLocation, spec.service_location_id)
            if location is None or location.status != LocationStatus.ACTIVE:
                raise ValidationError("The selected service location is not active.")
            if location.latitude is None or location.longitude is None:
                raise ValidationError(f"{location.location_name} has no map coordinates.")
            return _Point(
                ref=ref,
                label=location.location_name,
                latitude=_coord(location.latitude),
                longitude=_coord(location.longitude),
                address=location.address,
                kind="SERVICE_LOCATION",
                service_location_id=location.id,
            )
        # MAP_POINT and ADDRESS carry their own coordinates.
        return _Point(
            ref=ref,
            label=spec.label or "Selected point",
            latitude=float(spec.latitude),
            longitude=float(spec.longitude),
            address=spec.label if spec.kind == "ADDRESS" else None,
            kind=spec.kind,
        )

    async def _resolve_points(self, draft: DraftSpec) -> list[_Point]:
        max_stops = await self.config.get_int(KEY_MAX_STOPS)
        if len(draft.stops) > max_stops:
            raise RouteRuleViolationError(
                f"A route can contain at most {max_stops} stops."
            )
        keys = [(stop.kind, stop.id) for stop in draft.stops]
        if len(set(keys)) != len(keys):
            raise ValidationError("A stop can appear only once in a route.")
        if len(draft.waypoints) > MAX_WAYPOINTS:
            raise ValidationError(f"A route can contain at most {MAX_WAYPOINTS} waypoints.")

        start = await self._resolve_endpoint(draft.start, START_REF)
        end = await self._resolve_endpoint(draft.end, END_REF)

        customers = await self.customer_names([x.id for x in draft.stops if x.kind == "CUSTOMER"])
        services = await self.service_location_names(
            [x.id for x in draft.stops if x.kind == "SERVICE_LOCATION"]
        )
        stops: list[_Point] = []
        for spec in draft.stops:
            if spec.kind == "SERVICE_LOCATION":
                location = services.get(spec.id)
                if location is None or location.status != LocationStatus.ACTIVE:
                    raise ValidationError("One of the selected service locations is not active.")
                if location.latitude is None or location.longitude is None:
                    raise ValidationError(f"{location.location_name} has no map coordinates.")
                stops.append(
                    _Point(
                        ref=stop_ref(None, location.id),
                        label=location.location_name,
                        latitude=_coord(location.latitude),
                        longitude=_coord(location.longitude),
                        customer_code=location.service_code,
                        address=location.address,
                        kind="SERVICE_LOCATION",
                        service_location_id=location.id,
                    )
                )
                continue
            customer = customers.get(spec.id)
            if customer is None:
                raise ValidationError("One of the selected customers does not exist.")
            if customer.latitude is None or customer.longitude is None:
                raise ValidationError(f"{customer.customer_name} has no map coordinates.")
            stops.append(
                _Point(
                    ref=str(spec.id),
                    label=customer.customer_name,
                    latitude=_coord(customer.latitude),
                    longitude=_coord(customer.longitude),
                    customer_id=spec.id,
                    customer_code=customer.customer_code,
                    address=customer.formatted_address or customer.address,
                    kind="CUSTOMER",
                )
            )
        return [start, *stops, end]

    @staticmethod
    def _apply_waypoints(
        points: list[_Point], waypoints: list[WaypointSpec]
    ) -> tuple[dict[int, list[WaypointSpec]], list[dict[str, Any]], int]:
        """Attach each waypoint to the leg it was drawn on, if that leg still exists.

        Returns the waypoints per leg, the waypoints in stored form, and how many
        were dropped because their leg no longer exists after a stop change.
        """
        leg_by_refs = {
            (points[i].ref, points[i + 1].ref): i for i in range(len(points) - 1)
        }
        per_leg: dict[int, list[WaypointSpec]] = {}
        kept: list[dict[str, Any]] = []
        dropped = 0
        for wp in waypoints:
            leg = leg_by_refs.get((wp.from_ref, wp.to_ref))
            if leg is None:
                dropped += 1
                continue
            per_leg.setdefault(leg, []).append(wp)
            kept.append(
                {
                    "fromRef": wp.from_ref,
                    "toRef": wp.to_ref,
                    "latitude": wp.latitude,
                    "longitude": wp.longitude,
                }
            )
        return per_leg, kept, dropped

    async def _calculate(
        self, points: list[_Point], waypoints: list[WaypointSpec]
    ) -> _Calculation:
        per_leg, kept, dropped = self._apply_waypoints(points, waypoints)

        coords: list[Coordinate] = []
        point_position: list[int] = []
        for i, point in enumerate(points):
            coords.append(Coordinate(point.latitude, point.longitude))
            point_position.append(len(coords) - 1)
            if i < len(points) - 1:
                for wp in per_leg.get(i, []):
                    coords.append(Coordinate(wp.latitude, wp.longitude))

        result = await self.ors.directions(coords)
        segments = result.segments
        if len(segments) != len(coords) - 1:
            raise AppError(
                "Road route segments did not match the requested points.",
                code="ROUTE_GEOMETRY_MISMATCH",
            )

        legs: list[dict[str, Any]] = []
        for i in range(len(points) - 1):
            a, b = point_position[i], point_position[i + 1]
            legs.append(
                {
                    "fromRef": points[i].ref,
                    "toRef": points[i + 1].ref,
                    "distanceMeters": sum(segments[k][0] for k in range(a, b)),
                    "durationSeconds": sum(segments[k][1] for k in range(a, b)),
                }
            )

        warnings = []
        if dropped:
            warnings.append(
                f"{dropped} waypoint(s) were removed because the road leg they were "
                "drawn on no longer exists. Re-add them if still needed."
            )
        return _Calculation(
            legs=legs,
            waypoints=kept,
            geometry=result.geometry,
            total_distance_meters=result.distance_meters,
            total_duration_seconds=result.duration_seconds,
            warnings=warnings,
        )

    async def preview(self, draft: DraftSpec) -> PreviewResult:
        """Resolve and calculate a draft without writing anything."""
        points = await self._resolve_points(draft)
        calculation = await self._calculate(points, draft.waypoints)
        # Store only the waypoints that survived, so the saved draft matches what is shown.
        surviving = [
            WaypointSpec(w["fromRef"], w["toRef"], w["latitude"], w["longitude"])
            for w in calculation.waypoints
        ]
        saved_draft = DraftSpec(
            route_name=draft.route_name,
            description=draft.description,
            route_type=draft.route_type,
            start=draft.start,
            end=draft.end,
            stops=list(draft.stops),
            waypoints=surviving,
        )
        return PreviewResult(points=points, calculation=calculation, draft=saved_draft)

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    @staticmethod
    def _apply_endpoint(route: PlannedRoute, side: str, point: _Point, spec: EndpointSpec) -> None:
        setattr(route, f"{side}_kind", point.kind or spec.kind)
        setattr(route, f"{side}_customer_id", point.customer_id)
        setattr(route, f"{side}_warehouse_id", point.warehouse_id)
        setattr(route, f"{side}_service_location_id", point.service_location_id)
        setattr(route, f"{side}_label", point.label[:255])
        setattr(route, f"{side}_latitude", round(point.latitude, 7))
        setattr(route, f"{side}_longitude", round(point.longitude, 7))

    @staticmethod
    def _snapshot(route: PlannedRoute) -> dict[str, Any]:
        return {
            "routeName": route.route_name,
            "description": route.description,
            "routeType": route.route_type,
            "status": route.status,
            "version": route.version,
            "start": route.start_label,
            "end": route.end_label,
            "stops": [stop_key(s.customer_id, s.service_location_id) for s in route.stops],
            "waypoints": route.waypoints,
            "legs": route.legs,
            "totalDistanceMeters": route.total_distance_meters,
            "totalDurationSeconds": route.total_duration_seconds,
        }

    def _history(
        self, route: PlannedRoute, action: str, actor: User, extra: dict[str, Any] | None = None
    ) -> PlannedRouteHistory:
        snapshot = self._snapshot(route)
        if extra:
            snapshot.update(extra)
        return PlannedRouteHistory(
            route_id=route.id,
            route_code=route.route_code,
            action=action,
            actor_id=actor.id,
            actor_label=_actor_label(actor),
            snapshot=snapshot,
        )

    def _write_fields(
        self, route: PlannedRoute, draft: DraftSpec, preview: PreviewResult, actor: User
    ) -> None:
        route.route_name = draft.route_name.strip()[:255]
        route.description = (draft.description or "").strip() or None
        route.route_type = draft.route_type
        self._apply_endpoint(route, "start", preview.points[0], draft.start)
        self._apply_endpoint(route, "end", preview.points[-1], draft.end)
        route.waypoints = preview.calculation.waypoints
        route.legs = preview.calculation.legs
        route.geometry = preview.calculation.geometry
        route.total_distance_meters = preview.calculation.total_distance_meters
        route.total_duration_seconds = preview.calculation.total_duration_seconds
        route.calculated_at = datetime.now(timezone.utc)
        route.updated_by = actor.id
        route.updated_by_label = _actor_label(actor)

    @staticmethod
    def _replace_stops(route: PlannedRoute, stops: list[_Point]) -> None:
        route.stops = [
            PlannedRouteStop(
                position=index + 1,
                customer_id=point.customer_id,
                service_location_id=point.service_location_id,
                latitude=round(point.latitude, 7),
                longitude=round(point.longitude, 7),
            )
            for index, point in enumerate(stops)
        ]

    async def create(self, draft: DraftSpec, actor: User) -> tuple[PlannedRoute, list[str]]:
        preview = await self.preview(draft)
        route = PlannedRoute(
            route_code=_new_route_code(),
            route_name="",
            route_type=draft.route_type,
            status=ROUTE_STATUS_ENABLED,
            start_kind="MAP_POINT",
            start_label="",
            start_latitude=0,
            start_longitude=0,
            end_kind="MAP_POINT",
            end_label="",
            end_latitude=0,
            end_longitude=0,
            created_by=actor.id,
            created_by_label=_actor_label(actor),
            updated_by_label=_actor_label(actor),
            version=1,
            waypoints=[],
            legs=[],
        )
        self._write_fields(route, preview.draft, preview, actor)
        self._replace_stops(route, preview.points[1:-1])
        self.session.add(route)
        await self.session.flush()
        self.session.add(self._history(route, "CREATED", actor))
        await self.session.commit()
        return await self.get_route(route.id), preview.calculation.warnings

    async def update(
        self, route: PlannedRoute, draft: DraftSpec, expected_version: int, actor: User
    ) -> tuple[PlannedRoute, list[str]]:
        if route.version != expected_version:
            raise RouteVersionConflictError()
        preview = await self.preview(draft)
        # Stops are rewritten wholesale. Clear and flush first so the old rows are
        # deleted before the new ones are inserted; the (route_id, position) and
        # (route_id, customer_id) unique constraints would otherwise be checked
        # against rows that are about to go.
        route.stops.clear()
        await self.session.flush()
        self._write_fields(route, draft, preview, actor)
        self._replace_stops(route, preview.points[1:-1])
        route.version += 1
        await self.session.flush()
        self.session.add(self._history(route, "UPDATED", actor))
        await self.session.commit()
        return await self.get_route(route.id), preview.calculation.warnings

    async def set_status(
        self, route: PlannedRoute, enabled: bool, expected_version: int, actor: User
    ) -> PlannedRoute:
        if route.version != expected_version:
            raise RouteVersionConflictError()
        route.status = ROUTE_STATUS_ENABLED if enabled else ROUTE_STATUS_DISABLED
        route.version += 1
        route.updated_by = actor.id
        route.updated_by_label = _actor_label(actor)
        await self.session.flush()
        self.session.add(self._history(route, "ENABLED" if enabled else "DISABLED", actor))
        await self.session.commit()
        return await self.get_route(route.id)

    async def duplicate(self, source: PlannedRoute, actor: User) -> PlannedRoute:
        """Copy a route's configuration. The copy starts DISABLED so it cannot
        influence connection suggestions until someone reviews it.

        The stored geometry and totals are copied as-is: the endpoints and stops
        are identical, so no provider call is needed.
        """
        name = f"Copy of {source.route_name}"[:255]
        copy = PlannedRoute(
            route_code=_new_route_code(),
            route_name=name,
            description=source.description,
            route_type=source.route_type,
            status=ROUTE_STATUS_DISABLED,
            start_kind=source.start_kind,
            start_customer_id=source.start_customer_id,
            start_warehouse_id=source.start_warehouse_id,
            start_label=source.start_label,
            start_latitude=source.start_latitude,
            start_longitude=source.start_longitude,
            end_kind=source.end_kind,
            end_customer_id=source.end_customer_id,
            end_warehouse_id=source.end_warehouse_id,
            end_label=source.end_label,
            end_latitude=source.end_latitude,
            end_longitude=source.end_longitude,
            waypoints=list(source.waypoints or []),
            legs=list(source.legs or []),
            geometry=source.geometry,
            total_distance_meters=source.total_distance_meters,
            total_duration_seconds=source.total_duration_seconds,
            calculated_at=source.calculated_at,
            created_by=actor.id,
            created_by_label=_actor_label(actor),
            updated_by=actor.id,
            updated_by_label=_actor_label(actor),
            version=1,
            stops=[
                PlannedRouteStop(
                    position=s.position,
                    customer_id=s.customer_id,
                    service_location_id=s.service_location_id,
                    latitude=s.latitude,
                    longitude=s.longitude,
                )
                for s in source.stops
            ],
        )
        self.session.add(copy)
        await self.session.flush()
        self.session.add(
            self._history(copy, "DUPLICATED", actor, {"sourceRouteId": str(source.id)})
        )
        await self.session.commit()
        return await self.get_route(copy.id)

    async def delete(self, route: PlannedRoute, actor: User) -> None:
        # Record the deletion first. History is not a foreign key, so it outlives the route.
        self.session.add(self._history(route, "DELETED", actor))
        await self.session.flush()
        await self.session.delete(route)
        await self.session.commit()

    # ------------------------------------------------------------------
    # Insertion preview and connection checks
    # ------------------------------------------------------------------

    async def insertion_preview(
        self, route: PlannedRoute, customer_id: uuid.UUID, position: int
    ) -> PreviewResult:
        """What the route would look like with one customer added at ``position`` (1-based).

        Nothing is saved. The caller shows this and then saves it as a normal,
        version-checked update, which is the approval step.
        """
        existing = [stop_key(s.customer_id, s.service_location_id) for s in route.stops]
        if f"CUSTOMER:{customer_id}" in existing:
            raise ValidationError("That customer is already on this route.")
        max_stops = await self.config.get_int(KEY_MAX_STOPS)
        if len(route.stops) + 1 > max_stops:
            raise RouteRuleViolationError(f"This route already has the maximum of {max_stops} stops.")
        if not 1 <= position <= len(route.stops) + 1:
            raise ValidationError("Insert position is outside the route.")

        order = [
            StopSpec("SERVICE_LOCATION", s.service_location_id) if s.service_location_id
            else StopSpec("CUSTOMER", s.customer_id)
            for s in route.stops
        ]
        order.insert(position - 1, StopSpec("CUSTOMER", customer_id))
        draft = self._draft_from_route(route, stops=order)
        return await self.preview(draft)

    def _draft_from_route(self, route: PlannedRoute, stops: list[StopSpec]) -> DraftSpec:
        def endpoint(side: str) -> EndpointSpec:
            kind = getattr(route, f"{side}_kind")
            return EndpointSpec(
                kind=kind,
                customer_id=getattr(route, f"{side}_customer_id"),
                warehouse_id=getattr(route, f"{side}_warehouse_id"),
                service_location_id=getattr(route, f"{side}_service_location_id"),
                label=getattr(route, f"{side}_label"),
                latitude=float(getattr(route, f"{side}_latitude")),
                longitude=float(getattr(route, f"{side}_longitude")),
            )

        waypoints = [
            WaypointSpec(w["fromRef"], w["toRef"], float(w["latitude"]), float(w["longitude"]))
            for w in (route.waypoints or [])
        ]
        return DraftSpec(
            route_name=route.route_name,
            description=route.description,
            route_type=route.route_type,
            start=endpoint("start"),
            end=endpoint("end"),
            stops=stops,
            waypoints=waypoints,
        )

    async def connection_check(
        self,
        point: tuple[float, float],
        *,
        customer_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        max_stop_distance = await self.config.get_int(KEY_MAX_STOP_DISTANCE)
        max_additional = await self.config.get_int(KEY_MAX_ADDITIONAL_DISTANCE)
        max_stops = await self.config.get_int(KEY_MAX_STOPS)
        max_duration_seconds = (await self.config.get_int(KEY_MAX_DURATION_MINUTES)) * 60

        enabled = (
            await self.session.execute(
                select(PlannedRoute).where(PlannedRoute.status == ROUTE_STATUS_ENABLED)
            )
        ).scalars().all()

        # Stop names are needed for labels. Load them in one query for all routes.
        all_customer_ids = {s.customer_id for r in enabled for s in r.stops if s.customer_id}
        all_service_ids = {s.service_location_id for r in enabled for s in r.stops if s.service_location_id}
        names = await self.customer_names(list(all_customer_ids))
        service_names = await self.service_location_names(list(all_service_ids))

        skipped: list[dict[str, str]] = []
        candidates: list[tuple[float, PlannedRoute, list[_Point]]] = []
        for route in enabled:
            if customer_id and any(s.customer_id == customer_id for s in route.stops):
                skipped.append({"routeName": route.route_name, "reason": "Customer is already on this route."})
                continue
            if len(route.stops) + 1 > max_stops:
                skipped.append({"routeName": route.route_name, "reason": "Route is at its stop limit."})
                continue
            if route.total_distance_meters is None or len(route.legs or []) != len(route.stops) + 1:
                skipped.append({"routeName": route.route_name, "reason": "Route has no current calculation."})
                continue
            points = self._route_points(route, names, service_names)
            straight = min(haversine_meters(point, (p.latitude, p.longitude)) for p in points)
            # Road distance is never shorter than straight-line distance, so this
            # prefilter cannot exclude a route that would qualify.
            if straight > max_stop_distance:
                continue
            candidates.append((straight, route, points))

        candidates.sort(key=lambda c: c[0])
        candidates = candidates[:MAX_CANDIDATE_ROUTES]

        suggestions: list[dict[str, Any]] = []
        for _, route, points in candidates:
            suggestion = await self._evaluate_route(
                route,
                points,
                point,
                max_stop_distance=max_stop_distance,
                max_additional=max_additional,
                max_duration_seconds=max_duration_seconds,
                skipped=skipped,
            )
            if suggestion is not None:
                suggestions.append(suggestion)

        suggestions.sort(key=lambda s: (s["additionalDistanceMeters"], s["roadDistanceToStopMeters"]))
        suggestions = suggestions[:MAX_SUGGESTIONS]
        return {
            "suggestions": suggestions,
            "evaluatedRoutes": len(candidates),
            "enabledRoutes": len(enabled),
            "skippedRoutes": skipped,
            "message": None if suggestions else "No suitable existing route found for this customer.",
            "rules": {
                "maxStopDistanceMeters": max_stop_distance,
                "maxAdditionalDistanceMeters": max_additional,
                "maxStops": max_stops,
                "maxDurationMinutes": max_duration_seconds // 60,
            },
        }

    async def connection_preview(
        self,
        point: tuple[float, float],
        *,
        customer_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Road-accurate previews of where a new customer could join enabled routes.

        Read-only by construction: it reads routes, asks the routing provider for
        geometry, and returns the result. It never writes a route, a stop, a
        history row or a version number.
        """
        check = await self.connection_check(point, customer_id=customer_id)
        previews: list[dict[str, Any]] = []
        for suggestion in check["suggestions"][:MAX_PREVIEW_ROUTES]:
            route = await self.get_route(uuid.UUID(suggestion["routeId"]))
            names = await self.customer_names([s.customer_id for s in route.stops if s.customer_id])
            service_names = await self.service_location_names(
                [s.service_location_id for s in route.stops if s.service_location_id]
            )
            points = self._route_points(route, names, service_names)
            # Stop position p is points[p]; the new customer goes in front of it.
            insert_at = int(suggestion["suggestedInsertPosition"])
            candidate = _Point(
                ref=NEW_CUSTOMER_REF,
                label="New customer",
                latitude=point[0],
                longitude=point[1],
                kind="NEW_CUSTOMER",
            )
            proposed = points[:insert_at] + [candidate] + points[insert_at:]
            saved_waypoints = [
                WaypointSpec(w["fromRef"], w["toRef"], float(w["latitude"]), float(w["longitude"]))
                for w in (route.waypoints or [])
            ]
            calculation = await self._calculate(proposed, saved_waypoints)
            existing_distance = int(route.total_distance_meters or 0)
            existing_duration = int(route.total_duration_seconds or 0)
            previews.append({
                "routeId": str(route.id),
                "routeCode": route.route_code,
                "routeName": route.route_name,
                "nearestStopLabel": suggestion["nearestStopLabel"],
                "roadDistanceToStopMeters": suggestion["roadDistanceToStopMeters"],
                "suggestedInsertPosition": insert_at,
                "insertAfterLabel": suggestion["insertAfterLabel"],
                "insertBeforeLabel": suggestion["insertBeforeLabel"],
                "existingDistanceMeters": existing_distance,
                "existingDurationSeconds": existing_duration,
                "proposedDistanceMeters": calculation.total_distance_meters,
                "proposedDurationSeconds": calculation.total_duration_seconds,
                "additionalDistanceMeters": calculation.total_distance_meters - existing_distance,
                "additionalDurationSeconds": calculation.total_duration_seconds - existing_duration,
                "stopOrder": [pt.label for pt in proposed[1:-1]],
                "geometry": calculation.geometry,
                "warnings": calculation.warnings,
            })
        return {
            "candidate": {"latitude": point[0], "longitude": point[1]},
            "previews": previews,
            "message": None if previews else "No suitable connection found with existing enabled routes.",
            "evaluatedRoutes": check["evaluatedRoutes"],
            "enabledRoutes": check["enabledRoutes"],
        }

    @staticmethod
    def _route_points(
        route: PlannedRoute,
        names: dict[uuid.UUID, Customer],
        service_names: dict[uuid.UUID, ServiceLocation],
    ) -> list[_Point]:
        points = [
            _Point(
                ref=START_REF,
                label=route.start_label,
                latitude=float(route.start_latitude),
                longitude=float(route.start_longitude),
                kind=route.start_kind,
            )
        ]
        for stop in route.stops:
            if stop.service_location_id is not None:
                location = service_names.get(stop.service_location_id)
                points.append(
                    _Point(
                        ref=stop_ref(None, stop.service_location_id),
                        label=location.location_name if location else "Service location",
                        latitude=float(stop.latitude),
                        longitude=float(stop.longitude),
                        service_location_id=stop.service_location_id,
                        kind="SERVICE_LOCATION",
                    )
                )
                continue
            customer = names.get(stop.customer_id)
            points.append(
                _Point(
                    ref=str(stop.customer_id),
                    label=customer.customer_name if customer else "Customer",
                    latitude=float(stop.latitude),
                    longitude=float(stop.longitude),
                    customer_id=stop.customer_id,
                    kind="CUSTOMER",
                )
            )
        points.append(
            _Point(
                ref=END_REF,
                label=route.end_label,
                latitude=float(route.end_latitude),
                longitude=float(route.end_longitude),
                kind=route.end_kind,
            )
        )
        return points

    async def _evaluate_route(
        self,
        route: PlannedRoute,
        points: list[_Point],
        point: tuple[float, float],
        *,
        max_stop_distance: int,
        max_additional: int,
        max_duration_seconds: int,
        skipped: list[dict[str, str]],
    ) -> dict[str, Any] | None:
        matrix_points = [Coordinate(point[0], point[1])] + [
            Coordinate(p.latitude, p.longitude) for p in points
        ]
        matrix = await self.ors.matrix(matrix_points)

        # Row/column 0 is the candidate. Point k is at index k + 1.
        to_stop = [matrix.distances[0][k + 1] for k in range(len(points))]
        if all(d is None for d in to_stop):
            skipped.append({"routeName": route.route_name, "reason": "No road connection to this route."})
            return None
        nearest_index = min(
            (k for k in range(len(points)) if to_stop[k] is not None),
            key=lambda k: to_stop[k],
        )
        nearest_road = to_stop[nearest_index]
        if nearest_road > max_stop_distance:
            return None  # Too far by road. Not an error, simply not a candidate.

        legs = route.legs
        best: tuple[int, int, int, int] | None = None  # (detour_m, detour_s, leg_index, _)
        for i in range(len(points) - 1):
            d_in = matrix.distances[i + 1][0]   # point i -> candidate
            d_out = matrix.distances[0][i + 2]  # candidate -> point i+1
            t_in = matrix.durations[i + 1][0]
            t_out = matrix.durations[0][i + 2]
            if None in (d_in, d_out, t_in, t_out):
                continue
            detour_m = max(0, d_in + d_out - int(legs[i]["distanceMeters"]))
            detour_s = max(0, t_in + t_out - int(legs[i]["durationSeconds"]))
            if best is None or detour_m < best[0]:
                best = (detour_m, detour_s, i, 0)

        if best is None:
            return None
        detour_m, detour_s, leg_index, _ = best
        if detour_m > max_additional:
            return None
        new_duration = int(route.total_duration_seconds or 0) + detour_s
        if new_duration > max_duration_seconds:
            return None

        return {
            "routeId": str(route.id),
            "routeCode": route.route_code,
            "routeName": route.route_name,
            "nearestStopLabel": points[nearest_index].label,
            "nearestStopCustomerId": (
                str(points[nearest_index].customer_id) if points[nearest_index].customer_id else None
            ),
            "roadDistanceToStopMeters": int(nearest_road),
            "additionalDistanceMeters": int(detour_m),
            "additionalDurationSeconds": int(detour_s),
            # Leg i joins point i to point i+1. A new stop on that leg takes
            # 1-based stop position i+1.
            "suggestedInsertPosition": leg_index + 1,
            "insertAfterLabel": points[leg_index].label,
            "insertBeforeLabel": points[leg_index + 1].label,
            "updatedTotalDistanceMeters": int(route.total_distance_meters or 0) + int(detour_m),
            "updatedTotalDurationSeconds": new_duration,
            "stopCountAfterInsert": len(route.stops) + 1,
        }
