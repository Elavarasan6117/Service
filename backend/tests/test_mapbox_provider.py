"""Mapbox adapter: matrix ranking, route geometry, quota and token handling."""

from __future__ import annotations

import httpx
import pytest

from app.core.errors import RoutingProviderError, RoutingRateLimitError
from app.core.config import settings
from app.providers.base import Coordinate
from app.providers.mapbox import MapboxProvider
from app.providers.registry import get_route_preview_provider
import app.providers.registry as registry

ORIGIN = Coordinate(13.0827, 80.2707)
DEST = Coordinate(13.0900, 80.2800)
OTHER = Coordinate(13.0500, 80.2500)


def _provider(handler) -> tuple[MapboxProvider, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return MapboxProvider(access_token="pk.test-token", client=client), client


def test_registry_selects_mapbox_without_replacing_google_serviceability(monkeypatch):
    monkeypatch.setattr(settings, "ROUTE_PREVIEW_PROVIDER", "mapbox")
    monkeypatch.setattr(settings, "ROUTING_PROVIDER", "google_maps")
    monkeypatch.setattr(settings, "MAPBOX_ACCESS_TOKEN", "pk.test-token")
    monkeypatch.setattr(registry, "_route_preview", None)
    monkeypatch.setattr(registry, "_routing", None)

    preview = get_route_preview_provider()

    assert isinstance(preview.inner, MapboxProvider)
    assert preview.fallback is not None
    assert preview.fallback.name == "google_maps"
    assert registry._routing is preview.fallback


@pytest.mark.asyncio
async def test_matrix_returns_road_legs_and_none_for_unreachable():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={
            "code": "Ok",
            "distances": [[1234.6, None]],
            "durations": [[210.2, None]],
        })

    provider, client = _provider(handler)
    legs = await provider.get_driving_distance(ORIGIN, [DEST, OTHER])
    assert legs[0].distance_meters == 1235
    assert legs[0].duration_seconds == 210
    assert legs[0].provider == "mapbox"
    assert legs[1] is None
    assert "annotations=distance%2Cduration" in seen["url"]
    await client.aclose()


@pytest.mark.asyncio
async def test_directions_return_encoded_polyline_for_map_line():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "code": "Ok",
            "routes": [{"distance": 2400.4, "duration": 480, "geometry": "_p~iF~ps|U_ulLnnqC"}],
        })

    provider, client = _provider(handler)
    route = await provider.get_driving_route(ORIGIN, DEST)
    assert route.distance_meters == 2400
    assert route.geometry == "_p~iF~ps|U_ulLnnqC"
    assert route.geometry_format == "encoded_polyline_5"
    await client.aclose()


@pytest.mark.asyncio
async def test_quota_response_is_a_rate_limit_error_and_not_retried_here():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, json={"message": "Too Many Requests"})

    provider, client = _provider(handler)
    with pytest.raises(RoutingRateLimitError) as excinfo:
        await provider.get_driving_route(ORIGIN, DEST)
    assert excinfo.value.code == "PROVIDER_QUOTA_EXCEEDED"
    assert calls["count"] == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_token_never_appears_in_error_messages():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Not Authorized"})

    provider, client = _provider(handler)
    with pytest.raises(RoutingProviderError) as excinfo:
        await provider.get_driving_route(ORIGIN, DEST)
    assert excinfo.value.code == "PROVIDER_UNAUTHENTICATED"
    assert "pk.test-token" not in str(excinfo.value.message)
    await client.aclose()


@pytest.mark.asyncio
async def test_missing_token_is_a_configuration_error():
    provider = MapboxProvider(access_token="", client=httpx.AsyncClient())
    with pytest.raises(RoutingProviderError) as excinfo:
        await provider.get_driving_route(ORIGIN, DEST)
    assert excinfo.value.code == "PROVIDER_NOT_CONFIGURED"
    await provider.close()
