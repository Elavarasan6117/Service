"""Map data, dashboard metrics, warehouses and routes."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time as time_module
import uuid
from collections import OrderedDict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import Numeric, cast, func, or_, select

from app.api.deps import ConfigDep, DbSession, require
from app.core.config import settings
from app.core.enums import EntityStatus, LocationStatus, Permission, ServiceStatus
from app.core.errors import DuplicateResourceError, NotFoundError, ProviderError, RoutingProviderError
from app.core.logging import get_logger
from app.models.customer import Customer
from app.models.route import Route
from app.models.service_location import ServiceLocation
from app.models.serviceability_check import ServiceabilityCheck
from app.models.warehouse import Warehouse
from app.schemas.misc import (
    AreaCount,
    DashboardMetrics,
    MapCustomer,
    MapOperationsResponse,
    RouteCreate,
    RouteOut,
    ServiceLocationOut,
    WarehouseCreate,
    WarehouseOut,
    WarehouseUpdate,
)
from app.services.config_service import KEY_THRESHOLD
from app.services.spatial_search import SpatialSearchService
from app.providers.base import Coordinate, RouteDetail
from app.providers.registry import get_route_preview_provider
from app.models.user import User
from app.schemas.misc import (
    PreviewOrigin,
    PreviewRoute,
    RoutePreviewRequest,
    RoutePreviewResponse,
)
from app.services import cache as route_cache

router = APIRouter(tags=["map-and-dashboard"])
logger = get_logger(__name__)

_ROUTE_PREVIEW_MEMORY_CACHE: OrderedDict[str, tuple[float, str]] = OrderedDict()
_ROUTE_PREVIEW_MEMORY_CACHE_LIMIT = 256

IST = ZoneInfo(settings.TIMEZONE)


@router.post("/routes/preview", response_model=RoutePreviewResponse)
async def preview_vehicle_routes(
    payload: RoutePreviewRequest,
    session: DbSession,
    config: ConfigDep,
    user: User = Depends(require(Permission.VIEW)),
) -> RoutePreviewResponse:
    """Find road-nearest eligible origins and return independent route alternatives."""
    destination = Coordinate(payload.latitude, payload.longitude)
    threshold_meters = await config.get_int(KEY_THRESHOLD)
    # A bounding box reduces database rows before exact geographic filtering.
    latitude_delta = payload.search_radius_km / 110.6
    longitude_delta = payload.search_radius_km / (
        110.6 * max(abs(math.cos(math.radians(payload.latitude))), 0.05)
    )
    min_lat = max(-90.0, payload.latitude - latitude_delta)
    max_lat = min(90.0, payload.latitude + latitude_delta)
    min_lng = max(-180.0, payload.longitude - longitude_delta)
    max_lng = min(180.0, payload.longitude + longitude_delta)

    warehouses = (await session.execute(
        select(Warehouse).where(
            Warehouse.status == EntityStatus.ACTIVE,
            Warehouse.latitude.between(min_lat, max_lat),
            Warehouse.longitude.between(min_lng, max_lng),
        )
    )).scalars().all()
    customer_filters = [
        ServiceLocation.status == LocationStatus.ACTIVE,
        ServiceLocation.latitude.is_not(None),
        ServiceLocation.longitude.is_not(None),
        ServiceLocation.latitude.between(min_lat, max_lat),
        ServiceLocation.longitude.between(min_lng, max_lng),
    ]
    if payload.exclude_customer_id:
        customer_filters.append(or_(
            ServiceLocation.customer_id.is_(None),
            ServiceLocation.customer_id != payload.exclude_customer_id,
        ))
    existing_locations = (await session.execute(
        select(ServiceLocation).where(*customer_filters)
    )).scalars().all()

    def distance_km(lat: float, lng: float) -> float:
        lat1, lat2 = math.radians(payload.latitude), math.radians(lat)
        dlat, dlng = lat2 - lat1, math.radians(lng - payload.longitude)
        a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
        return 6371.0088 * 2 * math.asin(math.sqrt(a))

    candidates: list[tuple[PreviewOrigin, Coordinate, float, str]] = []
    for item in warehouses:
        lat, lng = float(item.latitude), float(item.longitude)
        air = distance_km(lat, lng)
        if air <= payload.search_radius_km:
            origin = PreviewOrigin(
                id=item.id, name=item.warehouse_name, kind="WAREHOUSE",
                latitude=lat, longitude=lng, distance_meters=None,
                address=item.address, selection_basis="GEOGRAPHIC_FALLBACK",
            )
            candidates.append((origin, Coordinate(lat, lng), air, item.updated_at.isoformat()))
    for item in existing_locations:
        lat, lng = float(item.latitude), float(item.longitude)
        air = distance_km(lat, lng)
        if air <= payload.search_radius_km:
            origin = PreviewOrigin(
                id=item.id, name=item.location_name, kind="CUSTOMER",
                latitude=lat, longitude=lng, distance_meters=None,
                address=item.address,
                selection_basis="GEOGRAPHIC_FALLBACK",
            )
            candidates.append((origin, Coordinate(lat, lng), air, item.updated_at.isoformat()))

    # Geographical distance only narrows the shortlist. The Routes API road
    # matrix ranks candidates independently for each origin type.
    candidates = [
        row for kind in ("WAREHOUSE", "CUSTOMER")
        for row in sorted(
            (candidate for candidate in candidates if candidate[0].kind == kind),
            key=lambda candidate: candidate[2],
        )[:payload.candidate_limit_per_type]
    ]
    provider = get_route_preview_provider()
    cache_key = _route_preview_cache_key(payload, provider.name, candidates, threshold_meters)
    cached = await _get_route_preview_cache(cache_key)
    if cached is not None:
        return cached

    routes: list[PreviewRoute] = []
    road_ranked: list[tuple[PreviewOrigin, Coordinate, int, int | None]] = []
    route_status = {"WAREHOUSE": "NO_NEARBY_LOCATION", "CUSTOMER": "NO_NEARBY_LOCATION"}
    route_message: dict[str, str | None] = {"WAREHOUSE": None, "CUSTOMER": None}
    has_warehouse_candidates = any(row[0].kind == "WAREHOUSE" for row in candidates)
    has_customer_candidates = any(row[0].kind == "CUSTOMER" for row in candidates)

    if not has_warehouse_candidates:
        active_warehouses = await session.scalar(
            select(func.count(Warehouse.id)).where(
                Warehouse.status == EntityStatus.ACTIVE,
                Warehouse.latitude.is_not(None),
                Warehouse.longitude.is_not(None),
                Warehouse.latitude.between(-90, 90),
                Warehouse.longitude.between(-180, 180),
            )
        )
        if not active_warehouses:
            route_status["WAREHOUSE"] = "NO_ACTIVE_WAREHOUSE"
            route_message["WAREHOUSE"] = "No active Warehouse with valid coordinates is configured."
        else:
            route_message["WAREHOUSE"] = (
                f"No active Warehouse with valid coordinates is within the "
                f"{payload.search_radius_km:g} km search radius."
            )

    customer_count_query = select(
        func.count(ServiceLocation.id),
        func.count(ServiceLocation.latitude),
        func.count(ServiceLocation.longitude),
    ).where(ServiceLocation.status == LocationStatus.ACTIVE)
    if payload.exclude_customer_id:
        customer_count_query = customer_count_query.where(or_(
            ServiceLocation.customer_id.is_(None),
            ServiceLocation.customer_id != payload.exclude_customer_id,
        ))
    total_customers, located_latitudes, located_longitudes = (
        await session.execute(customer_count_query)
    ).one()
    located_customers = min(located_latitudes, located_longitudes)
    if not has_customer_candidates:
        if not total_customers:
            route_status["CUSTOMER"] = "NO_ELIGIBLE_EXISTING_CUSTOMER"
            route_message["CUSTOMER"] = "No active customer location is available as a route origin."
        elif not located_customers:
            route_status["CUSTOMER"] = "MISSING_COORDINATES"
            route_message["CUSTOMER"] = "Active customer locations have no valid coordinates."
        else:
            route_message["CUSTOMER"] = (
                f"No active customer location with valid coordinates is within the "
                f"{payload.search_radius_km:g} km search radius."
            )
    for kind in ("WAREHOUSE", "CUSTOMER"):
        if any(row[0].kind == kind for row in candidates):
            route_status[kind] = "NO_DRIVING_ROUTE"

    # Fake distances have no matching road geometry and must never be shown as
    # actual driving routes.
    if provider.name == "fake":
        message = "The configured routing provider cannot supply real road routes. Configure an actual driving-routes provider."
        for kind, has_candidates in (
            ("WAREHOUSE", has_warehouse_candidates),
            ("CUSTOMER", has_customer_candidates),
        ):
            if has_candidates:
                route_status[kind] = "REAL_ROUTING_PROVIDER_REQUIRED"
                route_message[kind] = message
        return RoutePreviewResponse(
            destination_latitude=payload.latitude,
            destination_longitude=payload.longitude,
            destination_address=payload.destination_address,
            serviceability_status="NEEDS_VERIFICATION",
            serviceability_threshold_meters=threshold_meters,
            serviceability_message=message,
            nearest_warehouse=None,
            nearest_customer=None,
            routes=[],
            warehouse_route_status=route_status["WAREHOUSE"],
            customer_route_status=route_status["CUSTOMER"],
            warehouse_route_message=route_message["WAREHOUSE"],
            customer_route_message=route_message["CUSTOMER"],
            message=message if has_warehouse_candidates or has_customer_candidates else None,
        )

    matrix_error: ProviderError | None = None
    if candidates:
        try:
            legs = await provider.get_driving_distances(
                [row[1] for row in candidates], destination
            )
            if len(legs) != len(candidates):
                raise RoutingProviderError(
                    "The routing provider returned an incomplete candidate matrix.",
                    code="PROVIDER_RESPONSE_MISALIGNED",
                )
        except ProviderError as exc:
            matrix_error = exc
            legs = []
            status, message = _route_provider_failure(exc)
            for kind in ("WAREHOUSE", "CUSTOMER"):
                if any(row[0].kind == kind for row in candidates):
                    route_status[kind] = status
                    route_message[kind] = message
        for (origin, coordinate, _, _), leg in zip(candidates, legs):
            if leg is not None:
                road_ranked.append((origin.model_copy(update={
                    "distance_meters": leg.distance_meters,
                    "duration_seconds": leg.duration_seconds,
                    "selection_basis": "ROAD_DISTANCE",
                }), coordinate, leg.distance_meters, leg.duration_seconds))

    # If the matrix did not provide usable legs, calculate actual driving
    # routes for each origin shortlist and rank by those road distances. This
    # supports providers whose route endpoint works when matrix ranking does
    # not, without choosing a nearest origin by straight-line distance.
    precomputed_routes: dict[uuid.UUID, list[RouteDetail]] = {}
    ranked_by_matrix = {
        kind: any(row[0].kind == kind for row in road_ranked)
        for kind in ("WAREHOUSE", "CUSTOMER")
    }
    route_errors: dict[str, list[ProviderError]] = {
        "WAREHOUSE": [], "CUSTOMER": [],
    }
    quota_limited = matrix_error is not None and matrix_error.code in (
        "PROVIDER_QUOTA_EXCEEDED",
        "ROUTING_RATE_LIMITED",
    )
    # Some providers support route geometry but not matrix ranking. Rank each
    # origin type with actual route distances in that case; map distance is
    # only used to bound the shortlist and never selects a "nearest" origin.
    if not quota_limited:
        for kind in ("WAREHOUSE", "CUSTOMER"):
            if ranked_by_matrix[kind]:
                continue
            for origin, coordinate, _, _ in candidates:
                if origin.kind != kind:
                    continue
                try:
                    alternatives = await provider.get_driving_routes(coordinate, destination)
                except ProviderError as exc:
                    route_errors[kind].append(exc)
                    # No route is local to this pair; provider failures affect
                    # every remaining candidate and should stop extra calls.
                    if exc.code != "PROVIDER_NO_ROUTE":
                        break
                    continue
                if not alternatives:
                    continue
                shortest = min(alternatives, key=lambda route: route.distance_meters)
                road_origin = origin.model_copy(update={
                    "distance_meters": shortest.distance_meters,
                    "duration_seconds": shortest.duration_seconds,
                    "selection_basis": "ROAD_DISTANCE",
                })
                road_ranked.append((
                    road_origin, coordinate, shortest.distance_meters,
                    shortest.duration_seconds,
                ))
                precomputed_routes[origin.id] = alternatives

    customer_ranking_complete = not any(
        error.code != "PROVIDER_NO_ROUTE" for error in route_errors["CUSTOMER"]
    )
    warehouse_ranking_complete = not any(
        error.code != "PROVIDER_NO_ROUTE" for error in route_errors["WAREHOUSE"]
    )
    for kind in ("WAREHOUSE", "CUSTOMER"):
        if quota_limited and not ranked_by_matrix[kind] and any(
            row[0].kind == kind for row in candidates
        ):
            if kind == "WAREHOUSE":
                warehouse_ranking_complete = False
            else:
                customer_ranking_complete = False
    for kind in ("WAREHOUSE", "CUSTOMER"):
        if any(row[0].kind == kind for row in road_ranked):
            continue
        if route_errors[kind]:
            route_status[kind], route_message[kind] = _route_provider_failure(
                route_errors[kind][0]
            )
        elif any(row[0].kind == kind for row in candidates) and not quota_limited:
            route_status[kind] = "NO_DRIVING_ROUTE"
            route_message[kind] = "No four-wheeler driving route is available."
    if not warehouse_ranking_complete and has_warehouse_candidates:
        detail = route_message["WAREHOUSE"]
        warning = "Nearest warehouse could not be verified because road ranking was incomplete."
        route_message["WAREHOUSE"] = f"{detail} {warning}" if detail else warning
    if not customer_ranking_complete and has_customer_candidates:
        detail = route_message["CUSTOMER"]
        warning = "Nearest existing customer could not be verified because road ranking was incomplete."
        route_message["CUSTOMER"] = f"{detail} {warning}" if detail else warning

    # Keep only origins whose actual road distances can be ranked. A map-near
    # location is not enough to label a warehouse or customer as nearest.
    selected: list[tuple[PreviewOrigin, Coordinate, int, int | None]] = []
    for kind in ("WAREHOUSE", "CUSTOMER"):
        matches = sorted(
            (row for row in road_ranked if row[0].kind == kind),
            key=lambda row: row[2],
        )
        if matches:
            # Rank the full shortlist by road distance, then request geometry
            # only for the nearest origin of each type. The candidate limit
            # still controls ranking accuracy; drawing every candidate would
            # spend one extra geometry request per shortlist candidate.
            selected.append(matches[0])
            continue
    primary_customer_id = next(
        (origin.id for origin, _, _, _ in selected if origin.kind == "CUSTOMER"),
        None,
    )
    for index, (origin, coordinate, _, _) in enumerate(selected):
        # A quota error from the matrix applies to the same provider's route
        # endpoint too. Do not spend more requests retrying each candidate;
        # return the explicit unverifiable result instead.
        if quota_limited:
            continue
        is_primary_customer = origin.kind != "CUSTOMER" or origin.id == primary_customer_id
        alternatives = precomputed_routes.get(origin.id)
        if alternatives is None:
            try:
                alternatives = await provider.get_driving_routes(coordinate, destination)
            except ProviderError as exc:
                if is_primary_customer:
                    if exc.code == "PROVIDER_NO_ROUTE":
                        route_status[origin.kind] = "NO_DRIVING_ROUTE"
                        route_message[origin.kind] = "No four-wheeler driving route is available."
                    else:
                        route_status[origin.kind], route_message[origin.kind] = _route_provider_failure(exc)
                elif origin.kind == "CUSTOMER" and exc.code != "PROVIDER_NO_ROUTE":
                    _, message = _route_provider_failure(exc)
                    route_message["CUSTOMER"] = (
                        f"Some additional customer routes could not be loaded. {message}"
                    )
                if matrix_error and is_primary_customer and route_message[origin.kind]:
                    matrix_status, matrix_message = _route_provider_failure(matrix_error)
                    if matrix_status != route_status[origin.kind] or matrix_message != route_message[origin.kind]:
                        route_message[origin.kind] = (
                            f"Road-distance ranking failed: {matrix_message} "
                            f"Route calculation failed: {route_message[origin.kind]}"
                        )
                if exc.code != "PROVIDER_NO_ROUTE":
                    # A provider-level failure applies to the remaining route
                    # geometry requests too. Preserve routes already returned
                    # and stop consuming quota on every other candidate.
                    failure_status, failure_message = _route_provider_failure(exc)
                    for pending_origin, _, _, _ in selected[index + 1:]:
                        if pending_origin.kind == "CUSTOMER":
                            nearest_route_ready = any(
                                route.origin.kind == "CUSTOMER"
                                and route.origin.id == primary_customer_id
                                for route in routes
                            )
                            if nearest_route_ready:
                                route_message["CUSTOMER"] = (
                                    f"Some additional customer routes could not be loaded. {failure_message}"
                                )
                            else:
                                route_status["CUSTOMER"] = failure_status
                                route_message["CUSTOMER"] = failure_message
                    break
                continue
        if not alternatives:
            if is_primary_customer:
                route_status[origin.kind] = "NO_DRIVING_ROUTE"
                route_message[origin.kind] = "No four-wheeler driving route is available."
            continue
        if is_primary_customer:
            route_status[origin.kind] = "CALCULATED_UNVERIFIED"
        if is_primary_customer and not ranked_by_matrix["CUSTOMER"]:
            route_message["CUSTOMER"] = (
                "Existing customer locations were ranked by individually calculated road routes "
                "because matrix ranking did not return usable customer distances."
            )
        if origin.kind == "WAREHOUSE" and not ranked_by_matrix["WAREHOUSE"]:
            route_message["WAREHOUSE"] = (
                "Warehouse origins were ranked by individually calculated road routes "
                "because matrix ranking did not return usable warehouse distances."
            )
        for index, route in enumerate(alternatives):
            routes.append(PreviewRoute(
                id=f"{origin.kind.lower()}-{origin.id}-{index}", origin=origin,
                distance_meters=route.distance_meters,
                duration_seconds=route.duration_seconds, geometry=route.geometry,
                geometry_format=route.geometry_format, provider=route.provider,
                availability=(
                    "CALCULATED_UNVERIFIED"
                    if route.geometry and route.geometry_format == "encoded_polyline_5"
                    else "ROUTE_GEOMETRY_UNAVAILABLE"
                ),
            ))
    routes.sort(key=lambda route: route.distance_meters)
    nearest_customer = next(
        (row[0] for row in selected if row[0].kind == "CUSTOMER"), None
    )
    if not customer_ranking_complete:
        nearest_customer = None
    nearest_warehouse = next(
        (row[0] for row in selected if row[0].kind == "WAREHOUSE"), None
    )
    if not warehouse_ranking_complete:
        nearest_warehouse = None
    shortest_customer_route = min(
        (
            route for route in routes
            if route.origin.kind == "CUSTOMER"
            and nearest_customer is not None
            and route.origin.id == nearest_customer.id
        ),
        key=lambda route: route.distance_meters,
        default=None,
    )
    serviceability_status = "NEEDS_VERIFICATION"
    serviceability_distance = None
    serviceability_duration = None
    serviceability_message = route_message["CUSTOMER"]
    if (
        nearest_customer is not None
        and customer_ranking_complete
        and route_status["CUSTOMER"] == "CALCULATED_UNVERIFIED"
        and shortest_customer_route is not None
        and shortest_customer_route.geometry
        and shortest_customer_route.geometry_format == "encoded_polyline_5"
    ):
        serviceability_distance = shortest_customer_route.distance_meters
        serviceability_duration = shortest_customer_route.duration_seconds
        serviceability_status = (
            "AVAILABLE"
            if serviceability_distance <= threshold_meters
            else "NOT_AVAILABLE"
        )
        serviceability_message = None
        nearest_customer = nearest_customer.model_copy(update={
            "distance_meters": serviceability_distance,
            "duration_seconds": serviceability_duration,
        })
    elif not customer_ranking_complete:
        serviceability_message = route_message["CUSTOMER"] or (
            "One or more customer road routes could not be checked, so the nearest "
            "customer and serviceability result could not be verified."
        )
    elif serviceability_message is None:
        serviceability_message = (
            "An actual road distance and drawable route could not be verified."
        )
    response = RoutePreviewResponse(
        destination_latitude=payload.latitude, destination_longitude=payload.longitude,
        destination_address=payload.destination_address,
        serviceability_status=serviceability_status,
        serviceability_distance_meters=serviceability_distance,
        serviceability_duration_seconds=serviceability_duration,
        serviceability_threshold_meters=threshold_meters,
        serviceability_message=serviceability_message,
        nearest_warehouse=nearest_warehouse,
        nearest_customer=nearest_customer,
        routes=routes,
        warehouse_route_status=route_status["WAREHOUSE"],
        customer_route_status=route_status["CUSTOMER"],
        warehouse_route_message=route_message["WAREHOUSE"],
        customer_route_message=route_message["CUSTOMER"],
        message=(
            "No nearby active Warehouse or existing Customer with valid coordinates was found."
            if not candidates else None
        ),
    )
    await _store_route_preview_cache(cache_key, response)
    return response


def _route_preview_cache_key(
    payload: RoutePreviewRequest,
    provider_name: str,
    candidates: list[tuple[PreviewOrigin, Coordinate, float, str]],
    threshold_meters: int,
) -> str:
    snapshot = [
        (
            origin.kind, str(origin.id), origin.name, origin.address,
            round(origin.latitude, 6), round(origin.longitude, 6), updated_at,
        )
        for origin, _, _, updated_at in candidates
    ]
    fingerprint = hashlib.sha256(
        json.dumps(snapshot, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()[:24]
    request_key = (
        f"{provider_name}:{payload.latitude:.6f}:{payload.longitude:.6f}:"
        f"{payload.destination_address or ''}:{payload.search_radius_km:g}:"
        f"{payload.candidate_limit_per_type}:{payload.exclude_customer_id or ''}:"
        f"{threshold_meters}:{fingerprint}"
    )
    digest = hashlib.sha256(request_key.encode()).hexdigest()
    return f"route-preview:v6:{digest}"


async def _get_route_preview_cache(key: str) -> RoutePreviewResponse | None:
    cached = _get_route_preview_memory_cache(key)
    if cached is not None:
        return cached
    try:
        cached = await route_cache.get_redis().get(key)
        if cached:
            response = RoutePreviewResponse.model_validate_json(cached)
            _put_route_preview_memory_cache(key, cached)
            return response
    except Exception as exc:  # noqa: BLE001 - cache outages never break routing
        logger.warning("route_preview_cache_read_failed", error=type(exc).__name__)
    return None


async def _store_route_preview_cache(key: str, result: RoutePreviewResponse) -> None:
    # Cache only successful road-route responses. The candidate fingerprint in
    # the key invalidates entries when an origin is added, moved, or deactivated.
    stable_statuses = {
        "CALCULATED_UNVERIFIED", "NO_NEARBY_LOCATION", "NO_DRIVING_ROUTE",
        "MISSING_COORDINATES", "ROUTE_GEOMETRY_UNAVAILABLE",
        "NO_ELIGIBLE_EXISTING_CUSTOMER", "NO_ACTIVE_WAREHOUSE",
    }
    if not result.routes or any(
        route_status not in stable_statuses
        for route_status in (result.warehouse_route_status, result.customer_route_status)
    ):
        return
    ttl = max(1, min(settings.DEFAULT_ROUTE_CACHE_TTL_SECONDS, 300))
    serialized = result.model_dump_json()
    _put_route_preview_memory_cache(key, serialized, ttl)
    try:
        await route_cache.get_redis().setex(key, ttl, serialized)
    except Exception as exc:  # noqa: BLE001 - cache outages never break routing
        logger.warning("route_preview_cache_write_failed", error=type(exc).__name__)


def _get_route_preview_memory_cache(key: str) -> RoutePreviewResponse | None:
    now = time_module.monotonic()
    for cached_key, (expires_at, _) in list(_ROUTE_PREVIEW_MEMORY_CACHE.items()):
        if expires_at <= now:
            _ROUTE_PREVIEW_MEMORY_CACHE.pop(cached_key, None)
    cached = _ROUTE_PREVIEW_MEMORY_CACHE.get(key)
    if cached is None:
        return None
    _ROUTE_PREVIEW_MEMORY_CACHE.move_to_end(key)
    return RoutePreviewResponse.model_validate_json(cached[1])


def _put_route_preview_memory_cache(key: str, serialized: str, ttl: int = 300) -> None:
    _ROUTE_PREVIEW_MEMORY_CACHE[key] = (time_module.monotonic() + ttl, serialized)
    _ROUTE_PREVIEW_MEMORY_CACHE.move_to_end(key)
    while len(_ROUTE_PREVIEW_MEMORY_CACHE) > _ROUTE_PREVIEW_MEMORY_CACHE_LIMIT:
        _ROUTE_PREVIEW_MEMORY_CACHE.popitem(last=False)


def _route_provider_failure(exc: ProviderError) -> tuple[str, str]:
    code = str(exc.code).upper()
    message = _safe_route_provider_detail(str(exc.message))

    def with_provider_detail(summary: str) -> str:
        if not message or message in (
            "The routing provider did not respond in time. Please retry.",
            "The routing provider rate limit was reached. Please retry shortly.",
        ):
            return summary
        return f"{summary} Routing provider response: {message}"

    if code == "PROVIDER_NOT_CONFIGURED":
        return "ROUTING_PROVIDER_NOT_CONFIGURED", with_provider_detail("Configure a real road-routing provider and its backend credentials.")
    if code == "PROVIDER_REQUEST_DENIED":
        lower_message = message.lower()
        if "api key not valid" in lower_message or "invalid api key" in lower_message:
            return "ROUTING_API_KEY_INVALID", with_provider_detail(
                "Google rejected the backend API key. Verify GOOGLE_MAPS_API_KEY is a server-side key from the correct project and is allowed to use Routes API."
            )
        if "billing" in lower_message:
            return "ROUTING_BILLING_REQUIRED", with_provider_detail(
                "Google requires an active billing account for this Routes API request."
            )
        if "referer" in lower_message or "referrer" in lower_message:
            return "ROUTING_KEY_RESTRICTION_MISMATCH", with_provider_detail(
                "The backend key is restricted for browser referrers. Use a separate server-side key allowed to call Routes API; restrict it by IP only when Render has stable outbound IPs."
            )
        if "has not been used" in lower_message or "not enabled" in lower_message or "disabled" in lower_message:
            return "ROUTING_API_NOT_ENABLED", with_provider_detail(
                "Enable Routes API in the Google Cloud project that owns GOOGLE_MAPS_API_KEY."
            )
        return "ROUTING_PERMISSION_DENIED", with_provider_detail(
            "Google denied this Routes API request. Check project billing, Routes API enablement, and server-side API-key restrictions."
        )
    if code == "PROVIDER_UNAUTHENTICATED":
        return "ROUTING_API_KEY_INVALID", with_provider_detail(
            "Google did not accept the backend API key. Verify GOOGLE_MAPS_API_KEY and the key's project/API restrictions."
        )
    if code == "PROVIDER_CONNECT_ERROR":
        return "ROUTE_SERVICE_UNAVAILABLE", message
    if code == "PROVIDER_NO_ROUTE":
        return "NO_DRIVING_ROUTE", "No road route is available between these coordinates."
    if code == "PROVIDER_INVALID_REQUEST":
        return "ROUTING_INVALID_REQUEST", with_provider_detail("The routing service rejected the route coordinates or request.")
    if code in ("PROVIDER_RESPONSE_MISALIGNED", "PROVIDER_INVALID_RESPONSE"):
        return "ROUTING_INVALID_RESPONSE", with_provider_detail("The routing service returned an invalid response.")
    if code in ("PROVIDER_QUOTA_EXCEEDED", "ROUTING_RATE_LIMITED"):
        return "ROUTE_SERVICE_UNAVAILABLE", with_provider_detail("The routing service quota or rate limit was reached. Please retry shortly.")
    if code == "ROUTING_CIRCUIT_OPEN":
        return "ROUTE_SERVICE_UNAVAILABLE", message
    if code == "ROUTING_TIMEOUT":
        return "ROUTE_SERVICE_UNAVAILABLE", "The routing service timed out. Please retry."
    return "ROUTE_UNAVAILABLE", with_provider_detail("The routing service is temporarily unavailable. Please retry.")


def _safe_route_provider_detail(message: str) -> str:
    """Retain useful provider diagnostics without returning credentials."""
    safe = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "[redacted API key]", message)
    safe = re.sub(r"(?i)(api[_-]?key|access[_-]?token)\s*=\s*[^\s&,;]+", r"\1=[redacted]", safe)
    safe = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [redacted]", safe)
    return safe[:240]


# --- Map ----------------------------------------------------------------


@router.get("/map/operations", response_model=MapOperationsResponse)
async def map_operations(
    session: DbSession,
    config: ConfigDep,
    user: User = Depends(require(Permission.VIEW)),
    bbox: str | None = Query(
        None,
        description="minLng,minLat,maxLng,maxLat — restricts service locations to the viewport",
    ),
    customer_limit: int = Query(200, ge=1, le=2000),
    service_location_limit: int = Query(2000, ge=1, le=10000),
    since: datetime | None = Query(
        None, description="Only customers created at or after this timestamp"
    ),
) -> MapOperationsResponse:
    """Everything the operations map needs, in one request.

    Bounded deliberately: at 10,000+ service locations, an unbounded response
    would be tens of megabytes and would freeze the browser. The viewport
    filter plus limits keep the payload predictable.
    """
    threshold = await config.get_int(KEY_THRESHOLD)

    warehouses = (
        (
            await session.execute(
                select(Warehouse).where(Warehouse.status == EntityStatus.ACTIVE)
            )
        )
        .scalars()
        .all()
    )

    spatial = SpatialSearchService(session)
    if bbox:
        try:
            min_lng, min_lat, max_lng, max_lat = (float(p) for p in bbox.split(","))
        except ValueError as exc:
            raise NotFoundError(
                "bbox must be four comma-separated numbers: minLng,minLat,maxLng,maxLat"
            ) from exc
        locations = await spatial.locations_in_bbox(
            min_lat, min_lng, max_lat, max_lng, limit=service_location_limit
        )
    else:
        locations = list(
            (
                await session.execute(
                    select(ServiceLocation)
                    .where(ServiceLocation.status == LocationStatus.ACTIVE)
                    .limit(service_location_limit)
                )
            )
            .scalars()
            .all()
        )

    customer_conditions = [Customer.latitude.is_not(None)]
    if since:
        customer_conditions.append(Customer.created_at >= since)

    customers = (
        (
            await session.execute(
                select(Customer)
                .where(*customer_conditions)
                .order_by(Customer.created_at.desc())
                .limit(customer_limit)
            )
        )
        .scalars()
        .all()
    )

    return MapOperationsResponse(
        threshold_meters=threshold,
        center={
            "latitude": settings.MAP_DEFAULT_CENTER_LAT,
            "longitude": settings.MAP_DEFAULT_CENTER_LNG,
        },
        zoom=settings.MAP_DEFAULT_ZOOM,
        tile_url=settings.MAP_TILE_URL,
        tile_attribution=settings.MAP_TILE_ATTRIBUTION,
        warehouses=[WarehouseOut.model_validate(w) for w in warehouses],
        service_locations=[ServiceLocationOut.model_validate(s) for s in locations],
        customers=[
            MapCustomer(
                id=c.id,
                customer_code=c.customer_code,
                customer_name=c.customer_name,
                address=c.address,
                latitude=float(c.latitude),
                longitude=float(c.longitude),
                service_status=c.service_status,
                nearest_service_location_id=c.nearest_service_location_id,
                nearest_service_distance_meters=c.nearest_service_distance_meters,
            )
            for c in customers
        ],
        generated_at=datetime.now(timezone.utc),
    )


# --- Dashboard ----------------------------------------------------------


@router.get("/dashboard/metrics", response_model=DashboardMetrics)
async def dashboard_metrics(
    session: DbSession,
    config: ConfigDep,
    user: User = Depends(require(Permission.VIEW)),
    for_date: date | None = Query(None, alias="date"),
) -> DashboardMetrics:
    """Today's operational counters.

    The day boundary is Asia/Kolkata, not UTC. Using UTC would put the 05:30
    IST cutover in the middle of the Chennai working day and make "today"
    meaningless to the operations team.
    """
    target = for_date or datetime.now(IST).date()
    day_start = datetime.combine(target, time.min, tzinfo=IST).astimezone(timezone.utc)
    day_end = day_start + timedelta(days=1)

    threshold = await config.get_int(KEY_THRESHOLD)

    new_customers = await session.scalar(
        select(func.count())
        .select_from(Customer)
        .where(Customer.created_at >= day_start, Customer.created_at < day_end)
    )

    status_counts = dict(
        (
            await session.execute(
                select(Customer.service_status, func.count())
                .where(Customer.created_at >= day_start, Customer.created_at < day_end)
                .group_by(Customer.service_status)
            )
        ).all()
    )

    checks_today = [
        ServiceabilityCheck.created_at >= day_start,
        ServiceabilityCheck.created_at < day_end,
    ]

    total_checks = await session.scalar(
        select(func.count()).select_from(ServiceabilityCheck).where(*checks_today)
    )

    avg_distance = await session.scalar(
        select(func.avg(ServiceabilityCheck.calculated_distance_meters)).where(
            *checks_today,
            ServiceabilityCheck.calculated_distance_meters.is_not(None),
        )
    )

    median_distance = await session.scalar(
        select(
            func.percentile_cont(0.5).within_group(
                cast(ServiceabilityCheck.calculated_distance_meters, Numeric)
            )
        ).where(
            *checks_today,
            ServiceabilityCheck.calculated_distance_meters.is_not(None),
        )
    ) if session.bind.dialect.name == "postgresql" else None  # type: ignore[union-attr]

    cache_hits = await session.scalar(
        select(func.count())
        .select_from(ServiceabilityCheck)
        .where(*checks_today, ServiceabilityCheck.cache_hit.is_(True))
    )

    # Built once and reused in both select() and group_by(): two separate
    # func.coalesce(...) calls compile to two distinct bind parameters even
    # though they're textually identical, and Postgres (unlike SQLite) then
    # rejects the query as grouping on an expression absent from the SELECT.
    area_expr = func.coalesce(Customer.area, "Unspecified")
    by_area_rows = (
        await session.execute(
            select(area_expr, func.count())
            .where(Customer.created_at >= day_start, Customer.created_at < day_end)
            .group_by(area_expr)
            .order_by(func.count().desc())
            .limit(25)
        )
    ).all()

    return DashboardMetrics(
        date=target,
        new_customers=new_customers or 0,
        service_available=status_counts.get(ServiceStatus.AVAILABLE, 0),
        service_not_available=status_counts.get(ServiceStatus.NOT_AVAILABLE, 0),
        location_verification_required=status_counts.get(
            ServiceStatus.LOCATION_VERIFICATION_REQUIRED, 0
        ),
        route_calculation_errors=status_counts.get(
            ServiceStatus.ROUTE_CALCULATION_ERROR, 0
        ),
        pending_review=status_counts.get(ServiceStatus.PENDING_REVIEW, 0),
        average_distance_meters=int(avg_distance) if avg_distance else None,
        median_distance_meters=int(median_distance) if median_distance else None,
        threshold_meters=threshold,
        by_area=[AreaCount(area=area, count=count) for area, count in by_area_rows],
        total_checks=total_checks or 0,
        cache_hit_rate=(
            round((cache_hits or 0) / total_checks, 4) if total_checks else None
        ),
    )


# --- Warehouses ---------------------------------------------------------


@router.get("/warehouses", response_model=list[WarehouseOut])
async def list_warehouses(
    session: DbSession,
    user: User = Depends(require(Permission.VIEW)),
) -> list[WarehouseOut]:
    result = await session.execute(select(Warehouse).order_by(Warehouse.warehouse_code))
    return [WarehouseOut.model_validate(w) for w in result.scalars().all()]


@router.post(
    "/warehouses", response_model=WarehouseOut, status_code=status.HTTP_201_CREATED
)
async def create_warehouse(
    payload: WarehouseCreate,
    session: DbSession,
    user: User = Depends(require(Permission.CONFIG_WRITE_GENERAL)),
) -> WarehouseOut:
    latitude = Decimal(str(payload.latitude)).quantize(Decimal("0.0000001"))
    longitude = Decimal(str(payload.longitude)).quantize(Decimal("0.0000001"))
    existing_warehouse = await session.scalar(
        select(Warehouse).where(
            Warehouse.latitude == latitude,
            Warehouse.longitude == longitude,
        )
    )
    if existing_warehouse is not None:
        raise DuplicateResourceError(
            f"These coordinates already belong to warehouse "
            f"'{existing_warehouse.warehouse_name}' ({existing_warehouse.warehouse_code}). "
            "No location or type was changed."
        )
    existing_service = await session.scalar(
        select(ServiceLocation).where(
            ServiceLocation.latitude == latitude,
            ServiceLocation.longitude == longitude,
        )
    )
    if existing_service is not None:
        raise DuplicateResourceError(
            f"These coordinates already belong to service location "
            f"'{existing_service.location_name}' ({existing_service.service_code}). "
            "No location or type was changed."
        )
    warehouse = Warehouse(
        **payload.model_dump(exclude={"latitude", "longitude"}),
        latitude=latitude,
        longitude=longitude,
    )
    session.add(warehouse)
    await session.commit()
    await session.refresh(warehouse)
    return WarehouseOut.model_validate(warehouse)


@router.patch("/warehouses/{warehouse_id}", response_model=WarehouseOut)
async def update_warehouse(
    warehouse_id: uuid.UUID,
    payload: WarehouseUpdate,
    session: DbSession,
    user: User = Depends(require(Permission.CONFIG_WRITE_GENERAL)),
) -> WarehouseOut:
    warehouse = await session.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise NotFoundError(f"No warehouse with id {warehouse_id}.")

    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        if field in ("latitude", "longitude") and value is not None:
            setattr(warehouse, field, Decimal(str(value)))
        else:
            setattr(warehouse, field, value)

    await session.commit()
    await session.refresh(warehouse)
    return WarehouseOut.model_validate(warehouse)


@router.delete("/warehouses/{warehouse_id}", response_model=WarehouseOut)
async def deactivate_warehouse(
    warehouse_id: uuid.UUID,
    session: DbSession,
    user: User = Depends(require(Permission.CONFIG_WRITE_GENERAL)),
) -> WarehouseOut:
    """Soft delete, same convention as service locations: a warehouse can be
    referenced by historic service locations, so the row is deactivated
    rather than removed.
    """
    warehouse = await session.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise NotFoundError(f"No warehouse with id {warehouse_id}.")

    warehouse.status = EntityStatus.INACTIVE
    await session.commit()
    await session.refresh(warehouse)
    return WarehouseOut.model_validate(warehouse)


# --- Routes -------------------------------------------------------------


@router.get("/routes", response_model=list[RouteOut])
async def list_routes(
    session: DbSession,
    user: User = Depends(require(Permission.VIEW)),
) -> list[RouteOut]:
    result = await session.execute(select(Route).order_by(Route.route_code))
    return [RouteOut.model_validate(r) for r in result.scalars().all()]


@router.post("/routes", response_model=RouteOut, status_code=status.HTTP_201_CREATED)
async def create_route(
    payload: RouteCreate,
    session: DbSession,
    user: User = Depends(require(Permission.CONFIG_WRITE_GENERAL)),
) -> RouteOut:
    route = Route(**payload.model_dump())
    session.add(route)
    await session.commit()
    await session.refresh(route)
    return RouteOut.model_validate(route)
