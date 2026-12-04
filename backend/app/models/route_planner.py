"""Customer Route Planner tables.

Deliberately separate from ``routes`` (service-area routes) and from
``customers``. A planned route *references* existing customers and warehouses
by id; it never copies customer records.

Coordinates for endpoints and stops are stored as a snapshot taken when the
route was last calculated, so a saved route keeps the geometry it was
computed from even if a customer is later moved.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin

ROUTE_STATUS_ENABLED = "ENABLED"
ROUTE_STATUS_DISABLED = "DISABLED"
ENDPOINT_KINDS = ("CUSTOMER", "WAREHOUSE", "SERVICE_LOCATION", "MAP_POINT", "ADDRESS")
ROUTE_TYPES = ("CUSTOMER_ROUTE", "SERVICE_VISIT", "CUSTOM")


class PlannedRoute(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "planned_routes"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ENABLED', 'DISABLED')", name="ck_planned_routes_status"
        ),
        CheckConstraint("version >= 1", name="ck_planned_routes_version"),
    )

    route_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    route_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text)
    route_type: Mapped[str] = mapped_column(String(32), nullable=False, default="CUSTOMER_ROUTE")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ROUTE_STATUS_ENABLED, index=True
    )

    # Endpoints. Each is independently a customer, warehouse, map point or
    # address. Only the references that apply are set; the label and
    # coordinates are always set so the route stays displayable.
    start_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    start_customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("customers.id", ondelete="SET NULL")
    )
    start_warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("warehouses.id", ondelete="SET NULL")
    )
    start_service_location_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("service_locations.id", ondelete="SET NULL")
    )
    start_label: Mapped[str] = mapped_column(String(255), nullable=False)
    start_latitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)
    start_longitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)

    end_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    end_customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("customers.id", ondelete="SET NULL")
    )
    end_warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("warehouses.id", ondelete="SET NULL")
    )
    end_service_location_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("service_locations.id", ondelete="SET NULL")
    )
    end_label: Mapped[str] = mapped_column(String(255), nullable=False)
    end_latitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)
    end_longitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)

    # Manual road-shaping points. Each is attached to the leg between two
    # named references ("START", "END" or a customer id) so it survives
    # re-ordering only while that leg still exists. Shape:
    #   [{"fromRef", "toRef", "latitude", "longitude"}, ...]
    waypoints: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Calculated results, always recomputed by the server on save.
    # legs: [{"fromRef", "toRef", "distanceMeters", "durationSeconds"}, ...]
    legs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    geometry: Mapped[str | None] = mapped_column(Text)
    total_distance_meters: Mapped[int | None] = mapped_column(Integer)
    total_duration_seconds: Mapped[int | None] = mapped_column(Integer)
    calculated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_by_label: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_label: Mapped[str] = mapped_column(String(255), nullable=False)

    # Optimistic concurrency: a save must quote the version it was based on.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    stops: Mapped[list[PlannedRouteStop]] = relationship(
        back_populates="route",
        cascade="all, delete-orphan",
        order_by="PlannedRouteStop.position",
        lazy="selectin",
    )


class PlannedRouteStop(UUIDPrimaryKeyMixin, Base):
    """One stop: exactly one of an existing customer or an existing service location."""

    __tablename__ = "planned_route_stops"
    __table_args__ = (
        UniqueConstraint("route_id", "position", name="uq_planned_route_stops_position"),
        UniqueConstraint("route_id", "customer_id", name="uq_planned_route_stops_customer"),
        UniqueConstraint("route_id", "service_location_id", name="uq_planned_route_stops_service_location"),
        CheckConstraint("position >= 1", name="ck_planned_route_stops_position"),
        CheckConstraint(
            "(customer_id IS NULL) <> (service_location_id IS NULL)",
            name="ck_planned_route_stops_one_target",
        ),
    )

    route_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("planned_routes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("customers.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    service_location_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("service_locations.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    latitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)
    longitude: Mapped[Decimal] = mapped_column(Numeric(10, 7), nullable=False)

    route: Mapped[PlannedRoute] = relationship(back_populates="stops")


class PlannedRouteHistory(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Append-only record of every change to a planned route.

    ``route_id`` is deliberately not a foreign key: history must survive the
    deletion of the route it describes.
    """

    __tablename__ = "planned_route_history"

    route_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    route_code: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    actor_label: Mapped[str] = mapped_column(String(255), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
