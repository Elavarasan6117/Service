"""OpenRouteService client for the Customer Route Planner.

Used only by the route planner. Serviceability decisions keep using the
configured ROUTING_PROVIDER, so nothing here can change an AVAILABLE or
NOT_AVAILABLE result.

Two operations are exposed:

* ``directions``: one request for a whole route, including manual waypoints.
  Returning per-segment distances lets the caller compute exact per-leg
  metrics for every stop-to-stop leg in a single API call.
* ``matrix``: a full distance/duration matrix for the connection check.

Responses are cached in process for ``ROUTE_PLANNER_CACHE_TTL_SECONDS``.
Identical requests (the common case when an operator re-opens a route) cost
nothing. The cache is per worker; that is acceptable because it only saves
quota and never affects correctness.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.providers.base import Coordinate

logger = get_logger(__name__)

# ORS limits. Route planner callers stay inside these by construction (the
# route editor caps stops and waypoints), but the client enforces them too so
# a bad caller gets a clear error instead of a provider 400.
MAX_DIRECTIONS_COORDINATES = 50
MAX_MATRIX_LOCATIONS = 50

_CACHE_MAX_ENTRIES = 512


class RoutePlannerProviderError(AppError):
    """Road routing is unavailable for the planner. Never mapped to a business decision."""

    status_code = 503
    code = "ROUTE_PROVIDER_UNAVAILABLE"
    message = "Road routing is temporarily unavailable. Try again shortly."


class RoutePlannerNoRouteError(AppError):
    status_code = 422
    code = "NO_DRIVING_ROUTE"
    message = "No driving route could be found between the selected points."


@dataclass(frozen=True, slots=True)
class DirectionsResult:
    distance_meters: int
    duration_seconds: int
    # One (distance, duration) entry per consecutive coordinate pair, in order.
    segments: tuple[tuple[int, int], ...]
    # Encoded polyline, precision 5. The frontend already decodes this format.
    geometry: str


@dataclass(frozen=True, slots=True)
class MatrixResult:
    # distances[i][j] / durations[i][j] are None when j is unreachable from i.
    distances: list[list[int | None]]
    durations: list[list[int | None]]


class OpenRouteServiceClient:
    name = "openrouteservice"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = (settings.ORS_API_KEY if api_key is None else api_key).strip()
        self.base_url = (
            settings.ORS_BASE_URL if base_url is None else base_url
        ).strip().rstrip("/")
        self._client = client
        self._owns_client = client is None
        self._cache: dict[str, tuple[float, Any]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(settings.PROVIDER_TIMEOUT_SECONDS)
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------

    async def directions(self, points: list[Coordinate]) -> DirectionsResult:
        """Driving route through ``points`` in the given order."""
        if len(points) < 2:
            raise ValueError("A route needs at least two points.")
        if len(points) > MAX_DIRECTIONS_COORDINATES:
            raise ValueError(
                f"A route can contain at most {MAX_DIRECTIONS_COORDINATES} points."
            )
        body = {
            "coordinates": [[p.longitude, p.latitude] for p in points],
            "geometry": True,
            # ORS only returns the per-leg "segments" list when instructions are requested.
            # Without it the response has no leg distances and the route cannot be priced.
            "instructions": True,
            "units": "m",
        }
        data = await self._post_cached("/v2/directions/driving-car", body)
        try:
            route = data["routes"][0]
            summary = route["summary"]
            segments = tuple(
                (int(round(seg["distance"])), int(round(seg["duration"])))
                for seg in route["segments"]
            )
            return DirectionsResult(
                distance_meters=int(round(summary["distance"])),
                duration_seconds=int(round(summary["duration"])),
                segments=segments,
                geometry=str(route["geometry"]),
            )
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise RoutePlannerProviderError(
                "OpenRouteService returned an unexpected directions response."
            ) from exc

    async def matrix(self, points: list[Coordinate]) -> MatrixResult:
        """Full distance and duration matrix between every pair of ``points``."""
        if len(points) > MAX_MATRIX_LOCATIONS:
            raise ValueError(
                f"A matrix can contain at most {MAX_MATRIX_LOCATIONS} locations."
            )
        body = {
            "locations": [[p.longitude, p.latitude] for p in points],
            "metrics": ["distance", "duration"],
            "units": "m",
        }
        data = await self._post_cached("/v2/matrix/driving-car", body)
        try:
            distances = [
                [None if v is None else int(round(v)) for v in row]
                for row in data["distances"]
            ]
            durations = [
                [None if v is None else int(round(v)) for v in row]
                for row in data["durations"]
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise RoutePlannerProviderError(
                "OpenRouteService returned an unexpected matrix response."
            ) from exc
        return MatrixResult(distances=distances, durations=durations)

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    async def _post_cached(self, path: str, body: dict[str, Any]) -> Any:
        if not self.configured:
            raise RoutePlannerProviderError(
                "OpenRouteService is not configured. Add ORS_API_KEY=<your key> to backend/.env (or the project .env, or the Render environment) and restart the backend.",
                code="ROUTE_PROVIDER_NOT_CONFIGURED",
            )
        key = path + "|" + json.dumps(body, sort_keys=True, separators=(",", ":"))
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]

        data = await self._post(path, body)

        ttl = max(0, settings.ROUTE_PLANNER_CACHE_TTL_SECONDS)
        if ttl:
            if len(self._cache) >= _CACHE_MAX_ENTRIES:
                # Drop the entries that expire soonest. This is an upper bound
                # on memory, not an LRU; it is good enough for a small working set.
                for old_key, _ in sorted(self._cache.items(), key=lambda kv: kv[1][0])[
                    : _CACHE_MAX_ENTRIES // 4
                ]:
                    self._cache.pop(old_key, None)
            self._cache[key] = (now + ttl, data)
        return data

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        url = f"{self.base_url}{path}"
        headers = {
            # ORS takes the raw key in Authorization. It is never logged.
            "Authorization": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json, application/geo+json",
        }
        try:
            response = await self.client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning(
                "ors_transport_failed", operation=path, error_type=type(exc).__name__
            )
            raise RoutePlannerProviderError(
                "Could not reach OpenRouteService. Try again shortly."
            ) from exc

        if response.status_code == 200:
            try:
                return response.json()
            except ValueError as exc:
                raise RoutePlannerProviderError(
                    "OpenRouteService returned a non-JSON response."
                ) from exc

        detail = _error_detail(response)
        logger.warning(
            "ors_request_rejected",
            operation=path,
            status_code=response.status_code,
            ors_code=detail[0],
        )
        if response.status_code == 404 and detail[0] == 2010:
            # ORS: "Could not find routable point" / no route between points.
            raise RoutePlannerNoRouteError()
        if response.status_code in (401, 403):
            raise RoutePlannerProviderError(
                "OpenRouteService rejected the API key or its quota is exhausted. "
                "Check the key and the ORS dashboard.",
                code="ROUTE_PROVIDER_AUTH_OR_QUOTA",
            )
        if response.status_code == 429:
            raise RoutePlannerProviderError(
                "OpenRouteService request limit reached. Try again later.",
                code="ROUTE_PROVIDER_RATE_LIMITED",
            )
        if response.status_code == 400:
            raise RoutePlannerProviderError(
                f"OpenRouteService rejected the request: {detail[1]}",
                code="ROUTE_PROVIDER_INVALID_REQUEST",
            )
        raise RoutePlannerProviderError(
            f"OpenRouteService returned HTTP {response.status_code}."
        )


def _error_detail(response: httpx.Response) -> tuple[int | None, str]:
    """Extract ORS's error code and message without echoing the request."""
    try:
        error = response.json().get("error", {})
    except ValueError:
        return None, "no detail"
    if isinstance(error, dict):
        code = error.get("code")
        message = str(error.get("message", ""))[:200]
        return (code if isinstance(code, int) else None), message or "no detail"
    return None, str(error)[:200]


# ----------------------------------------------------------------------
# Process-wide instance and test seam
# ----------------------------------------------------------------------

_client: OpenRouteServiceClient | None = None


def get_openrouteservice() -> OpenRouteServiceClient:
    global _client
    if _client is None:
        _client = OpenRouteServiceClient()
    return _client


def set_openrouteservice(client: Any) -> None:
    """Test seam. Replaces the process-wide client."""
    global _client
    _client = client


async def close_openrouteservice() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None
