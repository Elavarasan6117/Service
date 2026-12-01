"""Resilience decorator applied to every provider.

Adapters stay thin and provider-specific; timeout, retry, circuit breaking,
metrics and cost accounting live here so they are identical no matter which
provider is configured, and so adding a provider cannot accidentally omit them.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, TypeVar

import httpx

from app.core.config import settings
from app.core.errors import (
    CircuitOpenError,
    ProviderError,
    RoutingProviderError,
    RoutingRateLimitError,
    RoutingTimeoutError,
)
from app.core.logging import get_logger
from app.core.metrics import (
    provider_circuit_state,
    provider_duration_seconds,
    provider_elements_total,
    provider_requests_total,
)
from app.providers.base import (
    AddressSuggestion,
    Coordinate,
    GeocodeResult,
    RouteDetail,
    RouteLeg,
)

logger = get_logger(__name__)

T = TypeVar("T")


class CircuitBreaker:
    """Stops hammering a provider that is already failing.

    Without this, a Google outage turns every serviceability check into
    ``max_retries`` doomed requests, multiplying latency and (for paid APIs)
    cost, while operations users stare at spinners. Open-circuit failures are
    immediate and still produce ROUTE_CALCULATION_ERROR, which is the correct,
    honest answer.
    """

    CLOSED, HALF_OPEN, OPEN = 0, 1, 2

    def __init__(self, name: str, fail_threshold: int, reset_seconds: int) -> None:
        self.name = name
        self.fail_threshold = fail_threshold
        self.reset_seconds = reset_seconds
        self._failures = 0
        self._opened_at: float | None = None
        self._lock = asyncio.Lock()
        self._half_open_probe = False

    @property
    def state(self) -> int:
        if self._opened_at is None:
            return self.CLOSED
        if time.monotonic() - self._opened_at >= self.reset_seconds:
            return self.HALF_OPEN
        return self.OPEN

    async def before_call(self) -> None:
        async with self._lock:
            state = self.state
            if state == self.HALF_OPEN:
                if self._half_open_probe:
                    provider_circuit_state.labels(provider=self.name).set(state)
                    raise CircuitOpenError(
                        "Routing is checking recovery after a temporary outage. Please retry shortly."
                    )
                self._half_open_probe = True
        provider_circuit_state.labels(provider=self.name).set(state)
        if state == self.OPEN:
            raise CircuitOpenError()

    async def on_success(self) -> None:
        async with self._lock:
            was_open = self._opened_at is not None
            self._failures = 0
            self._opened_at = None
            self._half_open_probe = False
        if was_open:
            logger.info("circuit_recovered", provider=self.name)
        provider_circuit_state.labels(provider=self.name).set(self.CLOSED)

    async def on_non_retryable_failure(self) -> None:
        """Release a half-open probe on a permanent request/config error."""
        async with self._lock:
            was_half_open = self._opened_at is not None and self.state == self.HALF_OPEN
            self._half_open_probe = False
            if was_half_open:
                # Bad credentials or malformed requests are not provider
                # outages. Stop gating on the old transient outage window.
                self._failures = 0
                self._opened_at = None
        if was_half_open:
            logger.info("circuit_probe_rejected_non_retryable", provider=self.name)
            provider_circuit_state.labels(provider=self.name).set(self.CLOSED)

    async def on_failure(self) -> None:
        async with self._lock:
            was_half_open = self._opened_at is not None
            self._half_open_probe = False
            self._failures += 1
            if was_half_open or self._failures >= self.fail_threshold:
                self._opened_at = time.monotonic()
                logger.error(
                    "circuit_opened",
                    provider=self.name,
                    failures=self._failures,
                    reset_seconds=self.reset_seconds,
                )
        provider_circuit_state.labels(provider=self.name).set(self.state)


async def _call_with_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    provider: str,
    operation: str,
    breaker: CircuitBreaker,
) -> T:
    await breaker.before_call()

    attempts = max(1, settings.PROVIDER_MAX_RETRIES)
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        start = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                fn(), timeout=settings.PROVIDER_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            last_error = RoutingTimeoutError()
            outcome = "timeout"
            retryable = True
        except RoutingRateLimitError as exc:
            last_error = exc
            outcome = "rate_limited"
            # A rate-limit/quota response is an explicit instruction from the
            # provider to stop sending requests. Retrying here multiplies the
            # load for every map drag and delays the honest verification error.
            retryable = False
        except httpx.TimeoutException:
            last_error = RoutingTimeoutError()
            outcome = "timeout"
            retryable = True
        except httpx.HTTPError as exc:
            last_error = RoutingProviderError(f"{provider} transport error: {exc}")
            outcome = "error"
            retryable = True
        except ProviderError as exc:
            last_error = exc
            outcome = "error"
            # Configuration and request-shape errors will fail identically on
            # retry; retrying them only wastes time and quota.
            retryable = exc.code not in (
                "PROVIDER_NOT_CONFIGURED",
                "PROVIDER_REQUEST_DENIED",
                "PROVIDER_UNAUTHENTICATED",
                "PROVIDER_INVALID_REQUEST",
                "PROVIDER_CLIENT_ERROR",
                "PROVIDER_NO_ROUTE",
            )
        else:
            elapsed = time.perf_counter() - start
            provider_duration_seconds.labels(
                provider=provider, operation=operation
            ).observe(elapsed)
            provider_requests_total.labels(
                provider=provider, operation=operation, outcome="success"
            ).inc()
            await breaker.on_success()
            return result

        elapsed = time.perf_counter() - start
        provider_duration_seconds.labels(
            provider=provider, operation=operation
        ).observe(elapsed)
        provider_requests_total.labels(
            provider=provider, operation=operation, outcome=outcome
        ).inc()
        logger.warning(
            "provider_attempt_failed",
            provider=provider,
            operation=operation,
            attempt=attempt,
            max_attempts=attempts,
            outcome=outcome,
            duration_ms=round(elapsed * 1000),
            error_code=getattr(last_error, "code", type(last_error).__name__),
        )

        if not retryable or attempt == attempts:
            break

        # Exponential backoff with full jitter, so a fleet of API workers
        # recovering from an outage does not retry in lockstep.
        base = settings.PROVIDER_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
        delay = random.uniform(0, base)
        logger.warning(
            "provider_retry",
            provider=provider,
            operation=operation,
            attempt=attempt,
            max_attempts=attempts,
            delay_seconds=round(delay, 3),
            error_code=getattr(last_error, "code", type(last_error).__name__),
        )
        await asyncio.sleep(delay)

    # Permanent request/configuration failures should be returned immediately,
    # but they are not evidence that the upstream is unhealthy and must not
    # trip the circuit. Only transient failures count toward opening it.
    #
    # A quota or rate-limit response is different: it is not retried within
    # this request, but it is a provider-wide signal. If it did not trip the
    # circuit, every later preview and check would keep calling a provider that
    # has already said "stop", and the fallback would never engage.
    if retryable or isinstance(last_error, RoutingRateLimitError):
        await breaker.on_failure()
    else:
        await breaker.on_non_retryable_failure()
    assert last_error is not None
    raise last_error


class ResilientRoutingProvider:
    """Wraps any RoutingProvider with timeout, retry, circuit breaking, metrics."""

    def __init__(self, inner: Any, fallback: Any | None = None) -> None:
        self.inner = inner
        self.fallback = fallback
        self.name = inner.name
        self._breaker = CircuitBreaker(
            inner.name,
            settings.PROVIDER_CIRCUIT_FAIL_THRESHOLD,
            settings.PROVIDER_CIRCUIT_RESET_SECONDS,
        )
        self._fallback_breaker = (
            CircuitBreaker(
                fallback.name,
                settings.PROVIDER_CIRCUIT_FAIL_THRESHOLD,
                settings.PROVIDER_CIRCUIT_RESET_SECONDS,
            )
            if fallback
            else None
        )

    async def get_driving_distance(
        self, origin: Coordinate, destinations: list[Coordinate]
    ) -> list[RouteLeg | None]:
        if not destinations:
            return []
        # Google bills route-matrix requests by element. Track every requested
        # destination, including pairs the provider reports as unreachable.
        provider_elements_total.labels(provider=self.name).inc(len(destinations))
        try:
            return await _call_with_retry(
                lambda: self.inner.get_driving_distance(origin, destinations),
                provider=self.name,
                operation="routes_compute_route_matrix",
                breaker=self._breaker,
            )
        except ProviderError:
            if self.fallback is None:
                raise
            logger.warning(
                "routing_fallback_engaged",
                primary=self.name,
                fallback=self.fallback.name,
            )
            assert self._fallback_breaker is not None
            return await _call_with_retry(
                lambda: self.fallback.get_driving_distance(origin, destinations),
                provider=self.fallback.name,
                operation="distance_matrix",
                breaker=self._fallback_breaker,
            )

    async def get_driving_distances(
        self, origins: list[Coordinate], destination: Coordinate
    ) -> list[RouteLeg | None]:
        if not origins:
            return []
        method = getattr(self.inner, "get_driving_distances", None)
        try:
            if method is not None:
                return await _call_with_retry(
                    lambda: method(origins, destination), provider=self.name,
                    operation="routes_compute_route_matrix", breaker=self._breaker,
                )
            results = []
            for origin in origins:
                results.extend(await self.get_driving_distance(origin, [destination]))
            return results
        except ProviderError:
            if self.fallback is None:
                raise
            fallback_method = getattr(self.fallback, "get_driving_distances", None)
            if fallback_method is not None:
                assert self._fallback_breaker is not None
                return await _call_with_retry(
                    lambda: fallback_method(origins, destination),
                    provider=self.fallback.name, operation="distance_matrix",
                    breaker=self._fallback_breaker,
                )
            results = []
            for origin in origins:
                results.extend(await self.fallback.get_driving_distance(origin, [destination]))
            return results

    async def get_driving_route(
        self, origin: Coordinate, destination: Coordinate
    ) -> RouteDetail:
        try:
            return await _call_with_retry(
                lambda: self.inner.get_driving_route(origin, destination),
                provider=self.name,
                operation="directions",
                breaker=self._breaker,
            )
        except ProviderError:
            if self.fallback is None:
                raise
            assert self._fallback_breaker is not None
            return await _call_with_retry(
                lambda: self.fallback.get_driving_route(origin, destination),
                provider=self.fallback.name,
                operation="directions",
                breaker=self._fallback_breaker,
            )

    async def get_driving_routes(
        self, origin: Coordinate, destination: Coordinate
    ) -> list[RouteDetail]:
        async def routes(provider: Any) -> list[RouteDetail]:
            method = getattr(provider, "get_driving_routes", None)
            if method is not None:
                return await method(origin, destination)
            return [await provider.get_driving_route(origin, destination)]

        try:
            return await _call_with_retry(
                lambda: routes(self.inner), provider=self.name,
                operation="directions_alternatives", breaker=self._breaker,
            )
        except ProviderError:
            if self.fallback is None:
                raise
            assert self._fallback_breaker is not None
            return await _call_with_retry(
                lambda: routes(self.fallback), provider=self.fallback.name,
                operation="directions_alternatives", breaker=self._fallback_breaker,
            )

    async def health_check(self) -> bool:
        return await self.inner.health_check()

    async def close(self) -> None:
        await self.inner.close()
        if self.fallback is not None:
            await self.fallback.close()


class ResilientGeocodingProvider:
    def __init__(self, inner: Any, fallback: Any | None = None) -> None:
        self.inner = inner
        self.fallback = fallback
        self.name = inner.name
        self._breaker = CircuitBreaker(
            f"{inner.name}_geocoding",
            settings.PROVIDER_CIRCUIT_FAIL_THRESHOLD,
            settings.PROVIDER_CIRCUIT_RESET_SECONDS,
        )
        self._fallback_breaker = (
            CircuitBreaker(
                f"{fallback.name}_geocoding",
                settings.PROVIDER_CIRCUIT_FAIL_THRESHOLD,
                settings.PROVIDER_CIRCUIT_RESET_SECONDS,
            )
            if fallback
            else None
        )

    async def _with_fallback(
        self,
        call: Callable[[], Awaitable[T]],
        fallback_call: Callable[[], Awaitable[T]],
        operation: str,
    ) -> tuple[T, bool]:
        try:
            result = await _call_with_retry(
                call,
                provider=self.name,
                operation=operation,
                breaker=self._breaker,
            )
            return result, False
        except ProviderError:
            if self.fallback is None:
                raise
            logger.warning(
                "geocoding_fallback_engaged",
                primary=self.name,
                fallback=self.fallback.name,
                operation=operation,
            )
            assert self._fallback_breaker is not None
            result = await _call_with_retry(
                fallback_call,
                provider=self.fallback.name,
                operation=operation,
                breaker=self._fallback_breaker,
            )
            return result, True

    async def geocode(self, address: str) -> GeocodeResult:
        result, used_fallback = await self._with_fallback(
            lambda: self.inner.geocode(address),
            lambda: self.fallback.geocode(address),
            "geocode",
        )
        if used_fallback:
            return replace(result, confidence="low", partial_match=True)
        return result

    async def geocode_place(
        self, place_id: str, address: str, session_token: str | None = None
    ) -> GeocodeResult:
        result, used_fallback = await self._with_fallback(
            lambda: self.inner.geocode_place(place_id, address, session_token),
            lambda: self.fallback.geocode(address),
            "geocode_place",
        )
        if used_fallback:
            return replace(result, confidence="low", partial_match=True)
        return result

    async def reverse_geocode(self, lat: float, lng: float) -> GeocodeResult:
        result, _ = await self._with_fallback(
            lambda: self.inner.reverse_geocode(lat, lng),
            lambda: self.fallback.reverse_geocode(lat, lng),
            "reverse_geocode",
        )
        return result

    async def autocomplete(
        self, query: str, session_token: str | None = None
    ) -> list[AddressSuggestion]:
        results, _ = await self._with_fallback(
            lambda: self.inner.autocomplete(query, session_token),
            lambda: self.fallback.autocomplete(query, session_token),
            "autocomplete",
        )
        return results

    async def health_check(self) -> bool:
        return await self.inner.health_check()

    async def close(self) -> None:
        await self.inner.close()
        if self.fallback is not None:
            await self.fallback.close()
