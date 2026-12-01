"""A Routes API quota error must open the circuit for later requests.

Before this was enforced, a 429/RESOURCE_EXHAUSTED response was returned
without retry but also without counting against the circuit breaker, so every
subsequent map preview or serviceability check re-sent requests to a provider
that had already refused them.
"""

from __future__ import annotations

import httpx
import pytest

from app.core.errors import CircuitOpenError, RoutingRateLimitError
from app.providers.base import Coordinate
from app.providers.google import GoogleMapsProvider
from app.providers.resilience import ResilientRoutingProvider


@pytest.mark.asyncio
async def test_quota_error_opens_circuit_and_stops_further_calls(monkeypatch):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, json={"error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "message": "Quota exceeded.",
        }})

    monkeypatch.setattr("app.core.config.settings.PROVIDER_MAX_RETRIES", 1)
    monkeypatch.setattr("app.core.config.settings.PROVIDER_CIRCUIT_FAIL_THRESHOLD", 1)
    monkeypatch.setattr("app.core.config.settings.PROVIDER_CIRCUIT_RESET_SECONDS", 600)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = ResilientRoutingProvider(
        GoogleMapsProvider(api_key="test-key", client=client)
    )
    origin, destination = Coordinate(13.08, 80.27), Coordinate(13.09, 80.28)

    with pytest.raises(RoutingRateLimitError):
        await provider.get_driving_routes(origin, destination)
    assert calls["count"] == 1

    # The circuit is now open: the second request must not reach the network.
    with pytest.raises(CircuitOpenError):
        await provider.get_driving_routes(origin, destination)
    assert calls["count"] == 1

    await client.aclose()
