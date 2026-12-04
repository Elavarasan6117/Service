"""Request and response contracts for the Customer Route Planner."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from app.schemas.common import CamelModel

EndpointKind = Literal["CUSTOMER", "WAREHOUSE", "SERVICE_LOCATION", "MAP_POINT", "ADDRESS"]
RouteType = Literal["CUSTOMER_ROUTE", "SERVICE_VISIT", "CUSTOM"]


# ----------------------------------------------------------------------
# Input
# ----------------------------------------------------------------------


class EndpointIn(CamelModel):
    kind: EndpointKind
    customer_id: uuid.UUID | None = None
    warehouse_id: uuid.UUID | None = None
    service_location_id: uuid.UUID | None = None
    label: str | None = Field(None, max_length=255)
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)

    @model_validator(mode="after")
    def _kind_fields(self) -> Self:
        if self.kind == "CUSTOMER" and self.customer_id is None:
            raise ValueError("A customer endpoint needs customerId.")
        if self.kind == "WAREHOUSE" and self.warehouse_id is None:
            raise ValueError("A warehouse endpoint needs warehouseId.")
        if self.kind == "SERVICE_LOCATION" and self.service_location_id is None:
            raise ValueError("A service location endpoint needs serviceLocationId.")
        if self.kind in ("MAP_POINT", "ADDRESS"):
            if self.latitude is None or self.longitude is None:
                raise ValueError("A map or address endpoint needs latitude and longitude.")
            if not self.label:
                raise ValueError("A map or address endpoint needs a label.")
        return self


class StopIn(CamelModel):
    customer_id: uuid.UUID | None = None
    service_location_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        if (self.customer_id is None) == (self.service_location_id is None):
            raise ValueError("A stop must be exactly one of customerId or serviceLocationId.")
        return self


class WaypointIn(CamelModel):
    # "START", "END", or a customer id. Names the leg the waypoint sits on.
    from_ref: str = Field(min_length=1, max_length=64)
    to_ref: str = Field(min_length=1, max_length=64)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class RouteDraftIn(CamelModel):
    route_name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(None, max_length=2000)
    route_type: RouteType = "CUSTOMER_ROUTE"
    start: EndpointIn
    end: EndpointIn
    stops: list[StopIn] = Field(default_factory=list)
    waypoints: list[WaypointIn] = Field(default_factory=list)

    @field_validator("route_name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Route name cannot be blank.")
        return value

    @model_validator(mode="after")
    def _unique_stops(self) -> Self:
        keys = [(s.customer_id, s.service_location_id) for s in self.stops]
        if len(set(keys)) != len(keys):
            raise ValueError("A stop can appear only once in a route.")
        return self


class RouteSaveIn(RouteDraftIn):
    # Required for updates (optimistic concurrency). Ignored on create.
    version: int | None = Field(None, ge=1)


class RouteStatusIn(CamelModel):
    enabled: bool
    version: int = Field(ge=1)


class InsertionPreviewIn(CamelModel):
    customer_id: uuid.UUID
    position: int = Field(ge=1, le=100)
    version: int = Field(ge=1)


class ConnectionCheckIn(CamelModel):
    customer_id: uuid.UUID | None = None
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        has_point = self.latitude is not None and self.longitude is not None
        if self.customer_id is None and not has_point:
            raise ValueError("Provide a customerId or a latitude and longitude.")
        return self


# ----------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------


class EndpointOut(CamelModel):
    kind: str
    customer_id: uuid.UUID | None
    warehouse_id: uuid.UUID | None
    service_location_id: uuid.UUID | None = None
    label: str
    latitude: float
    longitude: float


class StopOut(CamelModel):
    position: int
    customer_id: uuid.UUID | None
    service_location_id: uuid.UUID | None = None
    stop_kind: str = "CUSTOMER"
    customer_code: str | None
    customer_name: str
    address: str | None
    latitude: float
    longitude: float


class WaypointOut(CamelModel):
    from_ref: str
    to_ref: str
    latitude: float
    longitude: float


class LegOut(CamelModel):
    from_ref: str
    to_ref: str
    distance_meters: int
    duration_seconds: int


class RouteOut(CamelModel):
    id: uuid.UUID | None = None
    route_code: str | None = None
    route_name: str
    description: str | None
    route_type: str
    status: str | None = None
    start: EndpointOut
    end: EndpointOut
    stops: list[StopOut]
    waypoints: list[WaypointOut]
    legs: list[LegOut]
    geometry: str | None
    total_distance_meters: int
    total_distance_km: float
    total_duration_seconds: int
    estimated_duration_minutes: int
    created_by_label: str | None = None
    created_at: datetime | None = None
    updated_by_label: str | None = None
    updated_at: datetime | None = None
    calculated_at: datetime | None = None
    version: int | None = None
    warnings: list[str] = Field(default_factory=list)


class RoutePreviewOut(CamelModel):
    """A calculated draft. Nothing has been saved; the client saves it as a normal update."""

    draft: RouteDraftIn
    route: RouteOut


class RouteListItemOut(CamelModel):
    id: uuid.UUID
    route_code: str
    route_name: str
    start_label: str
    end_label: str
    stop_count: int
    total_distance_meters: int | None
    total_duration_seconds: int | None
    status: str
    version: int
    updated_by_label: str
    updated_at: datetime


class RouteListPage(CamelModel):
    items: list[RouteListItemOut]
    total: int
    page: int
    page_size: int


class RouteSummaryOut(CamelModel):
    total_routes: int
    enabled_routes: int
    disabled_routes: int
    customers_assigned: int
    total_distance_meters: int
    total_distance_km: float
    recently_updated: list[RouteListItemOut]


class ConnectionSuggestionOut(CamelModel):
    route_id: uuid.UUID
    route_code: str
    route_name: str
    nearest_stop_label: str
    nearest_stop_customer_id: uuid.UUID | None
    road_distance_to_stop_meters: int
    additional_distance_meters: int
    additional_duration_seconds: int
    suggested_insert_position: int
    insert_after_label: str
    insert_before_label: str
    updated_total_distance_meters: int
    updated_total_duration_seconds: int
    stop_count_after_insert: int


class SkippedRouteOut(CamelModel):
    route_name: str
    reason: str


class RouteRulesOut(CamelModel):
    max_stop_distance_meters: int
    max_additional_distance_meters: int
    max_stops: int
    max_duration_minutes: int


class ConnectionCheckOut(CamelModel):
    suggestions: list[ConnectionSuggestionOut]
    evaluated_routes: int
    enabled_routes: int
    skipped_routes: list[SkippedRouteOut]
    message: str | None
    rules: RouteRulesOut


class ConnectionPreviewSuggestionOut(CamelModel):
    route_id: uuid.UUID
    route_code: str
    route_name: str
    nearest_stop_label: str
    road_distance_to_stop_meters: int
    suggested_insert_position: int
    insert_after_label: str
    insert_before_label: str
    existing_distance_meters: int
    existing_duration_seconds: int
    proposed_distance_meters: int
    proposed_duration_seconds: int
    additional_distance_meters: int
    additional_duration_seconds: int
    stop_order: list[str]
    geometry: str | None
    warnings: list[str] = Field(default_factory=list)


class ConnectionPreviewOut(CamelModel):
    candidate: dict[str, float]
    previews: list[ConnectionPreviewSuggestionOut]
    message: str | None
    evaluated_routes: int
    enabled_routes: int
