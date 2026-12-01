"""Mapbox road routing adapter (Matrix API for ranking, Directions API for lines).

Mapbox is a hosted road router with its own quota, separate from Google's
Routes API. It is selected with ``ROUTING_PROVIDER=mapbox`` or as
``ROUTE_PREVIEW_PROVIDER=mapbox``. The access token is read from
``MAPBOX_ACCESS_TOKEN`` and is never logged or placed in exception messages.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.core.config import settings
from app.core.enums import DistanceType
from app.core.errors import RoutingProviderError, RoutingRateLimitError
from app.core.logging import get_logger
from app.providers.base import Coordinate, RouteDetail, RouteLeg

logger = get_logger(__name__)

_BASE_URL = "https://api.mapbox.com"
# Mapbox's driving Matrix API accepts at most 25 coordinates per request.
_MATRIX_MAX_COORDINATES = 25


def _coords(points: list[Coordinate]) -> str:
    # Mapbox uses longitude,latitude order.
    return ";".join(f"{p.longitude:.6f},{p.latitude:.6f}" for p in points)


class MapboxProvider:
    name = "mapbox"

    def __init__(
        self, access_token: str | None = None, client: httpx.AsyncClient | None = None
    ) -> None:
        token = settings.MAPBOX_ACCESS_TOKEN if access_token is None else access_token
        self._token = token.strip()
        self._client = client
        self._owns_client = client is None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(settings.PROVIDER_TIMEOUT_SECONDS),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    # -- HTTP ----------------------------------------------------------------

    async def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        if not self._token:
            raise RoutingProviderError(
                "MAPBOX_ACCESS_TOKEN is not configured.",
                code="PROVIDER_NOT_CONFIGURED",
            )
        response = await self.client.get(
            f"{_BASE_URL}{path}",
            params={**params, "access_token": self._token},
        )
        if response.status_code == 429:
            raise RoutingRateLimitError(
                "Mapbox request quota or rate limit was reached.",
                code="PROVIDER_QUOTA_EXCEEDED",
            )
        if response.status_code in (401, 403):
            raise RoutingProviderError(
                "Mapbox rejected the access token or the request.",
                code="PROVIDER_UNAUTHENTICATED" if response.status_code == 401 else "PROVIDER_REQUEST_DENIED",
            )
        if response.status_code >= 500:
            raise RoutingProviderError(
                f"Mapbox returned HTTP {response.status_code}.",
                code="PROVIDER_HTTP_5XX",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise RoutingProviderError(
                "Mapbox returned a non-JSON response.", code="PROVIDER_INVALID_RESPONSE"
            ) from exc
        if response.status_code >= 400:
            code = payload.get("code") if isinstance(payload, dict) else None
            raise RoutingProviderError(
                f"Mapbox returned HTTP {response.status_code} ({code or 'error'}).",
                code="PROVIDER_INVALID_REQUEST",
            )
        if not isinstance(payload, dict):
            raise RoutingProviderError(
                "Mapbox returned an unexpected response.", code="PROVIDER_INVALID_RESPONSE"
            )
        return payload

    # -- Matrix (ranking) ----------------------------------------------------

    async def _matrix(
        self, sources: list[Coordinate], destinations: list[Coordinate]
    ) -> list[list[RouteLeg | None]]:
        """Return rows aligned to ``sources`` and columns aligned to ``destinations``."""
        if not sources or not destinations:
            return [[None] * len(destinations) for _ in sources]
        if len(sources) + len(destinations) > _MATRIX_MAX_COORDINATES:
            raise RoutingProviderError(
                "Too many coordinates for one Mapbox matrix request.",
                code="PROVIDER_INVALID_REQUEST",
            )
        points = [*sources, *destinations]
        source_index = ";".join(str(i) for i in range(len(sources)))
        destination_index = ";".join(
            str(i) for i in range(len(sources), len(points))
        )
        payload = await self._get_json(
            f"/directions-matrix/v1/mapbox/driving/{_coords(points)}",
            {
                "sources": source_index,
                "destinations": destination_index,
                "annotations": "distance,duration",
            },
        )
        if payload.get("code") != "Ok":
            raise RoutingProviderError(
                f"Mapbox matrix returned {payload.get('code', 'an error')}.",
                code="PROVIDER_INVALID_RESPONSE",
            )
        distances = payload.get("distances")
        durations = payload.get("durations") or []
        if not isinstance(distances, list) or len(distances) != len(sources):
            raise RoutingProviderError(
                "Mapbox matrix response did not match the request.",
                code="PROVIDER_RESPONSE_MISALIGNED",
            )

        rows: list[list[RouteLeg | None]] = []
        for row_index, row in enumerate(distances):
            if not isinstance(row, list) or len(row) != len(destinations):
                raise RoutingProviderError(
                    "Mapbox matrix row length did not match the request.",
                    code="PROVIDER_RESPONSE_MISALIGNED",
                )
            out: list[RouteLeg | None] = []
            for col_index, value in enumerate(row):
                # Mapbox returns null for pairs with no route.
                if value is None:
                    out.append(None)
                    continue
                duration = None
                if row_index < len(durations) and isinstance(durations[row_index], list):
                    raw = durations[row_index][col_index]
                    duration = int(round(float(raw))) if raw is not None else None
                out.append(
                    RouteLeg(
                        distance_meters=int(round(float(value))),
                        duration_seconds=duration,
                        distance_type=DistanceType.ROAD_DISTANCE,
                        provider=self.name,
                    )
                )
            rows.append(out)
        return rows

    async def get_driving_distance(
        self, origin: Coordinate, destinations: list[Coordinate]
    ) -> list[RouteLeg | None]:
        if not destinations:
            return []
        results: list[RouteLeg | None] = []
        step = _MATRIX_MAX_COORDINATES - 1
        for start in range(0, len(destinations), step):
            chunk = destinations[start : start + step]
            results.extend((await self._matrix([origin], chunk))[0])
        return results

    async def get_driving_distances(
        self, origins: list[Coordinate], destination: Coordinate
    ) -> list[RouteLeg | None]:
        if not origins:
            return []
        results: list[RouteLeg | None] = []
        step = _MATRIX_MAX_COORDINATES - 1
        for start in range(0, len(origins), step):
            chunk = origins[start : start + step]
            matrix = await self._matrix(chunk, [destination])
            results.extend(row[0] for row in matrix)
        return results

    # -- Directions (map lines) ----------------------------------------------

    async def _directions(
        self, origin: Coordinate, destination: Coordinate, *, alternatives: bool
    ) -> list[RouteDetail]:
        payload = await self._get_json(
            f"/directions/v5/mapbox/driving/{_coords([origin, destination])}",
            {
                "alternatives": "true" if alternatives else "false",
                "geometries": "polyline",
                "overview": "full",
                "steps": "false",
            },
        )
        if payload.get("code") != "Ok" or not payload.get("routes"):
            code = payload.get("code", "NoRoute")
            raise RoutingProviderError(
                f"No driving route found between these points ({code}).",
                code="PROVIDER_NO_ROUTE",
            )
        routes: list[RouteDetail] = []
        for route in payload["routes"]:
            if not isinstance(route, dict):
                continue
            distance = route.get("distance")
            if not isinstance(distance, (int, float)) or isinstance(distance, bool):
                raise RoutingProviderError(
                    "Mapbox returned a route without a valid road distance.",
                    code="PROVIDER_INVALID_RESPONSE",
                )
            geometry = route.get("geometry")
            if geometry is not None and not isinstance(geometry, str):
                raise RoutingProviderError(
                    "Mapbox returned invalid route geometry.",
                    code="PROVIDER_INVALID_RESPONSE",
                )
            duration = route.get("duration")
            routes.append(
                RouteDetail(
                    distance_meters=int(round(float(distance))),
                    duration_seconds=int(round(float(duration))) if duration is not None else None,
                    geometry=geometry,
                    geometry_format="encoded_polyline_5" if geometry else "none",
                    provider=self.name,
                    distance_type=DistanceType.ROAD_DISTANCE,
                )
            )
        if not routes:
            raise RoutingProviderError(
                "No driving route found between these points.",
                code="PROVIDER_NO_ROUTE",
            )
        return routes

    async def get_driving_route(
        self, origin: Coordinate, destination: Coordinate
    ) -> RouteDetail:
        return (await self._directions(origin, destination, alternatives=False))[0]

    async def get_driving_routes(
        self, origin: Coordinate, destination: Coordinate
    ) -> list[RouteDetail]:
        return await self._directions(origin, destination, alternatives=True)

    async def health_check(self) -> bool:
        if not self._token:
            return False
        try:
            await self._get_json(
                f"/directions/v5/mapbox/driving/{_coords([Coordinate(13.0827, 80.2707), Coordinate(13.0850, 80.2100)])}",
                {"overview": "false"},
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("mapbox_health_check_failed", error_type=type(exc).__name__)
            return False
