"""Customer Route Planner tables and admin-configurable connection rules.

Purely additive: no existing table is altered. Downgrade drops only what this
revision created.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "planned_routes",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("route_code", sa.String(32), nullable=False),
        sa.Column("route_name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text),
        sa.Column("route_type", sa.String(32), nullable=False, server_default="CUSTOMER_ROUTE"),
        sa.Column("status", sa.String(16), nullable=False, server_default="ENABLED"),
        sa.Column("start_kind", sa.String(16), nullable=False),
        sa.Column("start_customer_id", sa.Uuid(as_uuid=True), sa.ForeignKey("customers.id", ondelete="SET NULL")),
        sa.Column("start_warehouse_id", sa.Uuid(as_uuid=True), sa.ForeignKey("warehouses.id", ondelete="SET NULL")),
        sa.Column("start_label", sa.String(255), nullable=False),
        sa.Column("start_latitude", sa.Numeric(10, 7), nullable=False),
        sa.Column("start_longitude", sa.Numeric(10, 7), nullable=False),
        sa.Column("end_kind", sa.String(16), nullable=False),
        sa.Column("end_customer_id", sa.Uuid(as_uuid=True), sa.ForeignKey("customers.id", ondelete="SET NULL")),
        sa.Column("end_warehouse_id", sa.Uuid(as_uuid=True), sa.ForeignKey("warehouses.id", ondelete="SET NULL")),
        sa.Column("end_label", sa.String(255), nullable=False),
        sa.Column("end_latitude", sa.Numeric(10, 7), nullable=False),
        sa.Column("end_longitude", sa.Numeric(10, 7), nullable=False),
        sa.Column("waypoints", sa.JSON, nullable=False),
        sa.Column("legs", sa.JSON, nullable=False),
        sa.Column("geometry", sa.Text),
        sa.Column("total_distance_meters", sa.Integer),
        sa.Column("total_duration_seconds", sa.Integer),
        sa.Column("calculated_at", sa.DateTime(timezone=True)),
        sa.Column("created_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_by_label", sa.String(255), nullable=False),
        sa.Column("updated_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("updated_by_label", sa.String(255), nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('ENABLED', 'DISABLED')", name="ck_planned_routes_status"),
        sa.CheckConstraint("version >= 1", name="ck_planned_routes_version"),
    )
    op.create_index("ix_planned_routes_route_code", "planned_routes", ["route_code"], unique=True)
    op.create_index("ix_planned_routes_route_name", "planned_routes", ["route_name"])
    op.create_index("ix_planned_routes_status", "planned_routes", ["status"])

    op.create_table(
        "planned_route_stops",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "route_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("planned_routes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column(
            "customer_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("latitude", sa.Numeric(10, 7), nullable=False),
        sa.Column("longitude", sa.Numeric(10, 7), nullable=False),
        sa.UniqueConstraint("route_id", "position", name="uq_planned_route_stops_position"),
        sa.UniqueConstraint("route_id", "customer_id", name="uq_planned_route_stops_customer"),
        sa.CheckConstraint("position >= 1", name="ck_planned_route_stops_position"),
    )
    op.create_index("ix_planned_route_stops_route_id", "planned_route_stops", ["route_id"])
    op.create_index("ix_planned_route_stops_customer_id", "planned_route_stops", ["customer_id"])

    # No foreign key on route_id: history must outlive the route it describes.
    op.create_table(
        "planned_route_history",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("route_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("route_code", sa.String(32), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("actor_label", sa.String(255), nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_planned_route_history_route_id", "planned_route_history", ["route_id"])
    op.create_index("ix_planned_route_history_created_at", "planned_route_history", ["created_at"])

    # Connection rules. Admin-only and audited through the existing config API.
    op.execute(
        """
        INSERT INTO app_config (key, value, value_type, description, requires_admin, min_value, max_value)
        VALUES
        ('ROUTE_PLANNER_MAX_STOP_DISTANCE_METERS', '2000', 'INT',
         'Route planner: a new customer may join a route only if its nearest route point is within this road distance.',
         true, '100', '50000'),

        ('ROUTE_PLANNER_MAX_ADDITIONAL_DISTANCE_METERS', '3000', 'INT',
         'Route planner: largest extra road distance a new stop may add to a route.',
         true, '0', '100000'),

        ('ROUTE_PLANNER_MAX_STOPS', '25', 'INT',
         'Route planner: maximum customer stops per route. Above 25 the connection check would exceed the routing matrix size.',
         true, '2', '25'),

        ('ROUTE_PLANNER_MAX_DURATION_MINUTES', '240', 'INT',
         'Route planner: longest total driving time a route may reach after a new stop is added.',
         true, '10', '1440')
        """
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM app_config WHERE key LIKE 'ROUTE_PLANNER_%'"
    )
    op.drop_index("ix_planned_route_history_created_at", table_name="planned_route_history")
    op.drop_index("ix_planned_route_history_route_id", table_name="planned_route_history")
    op.drop_table("planned_route_history")
    op.drop_index("ix_planned_route_stops_customer_id", table_name="planned_route_stops")
    op.drop_index("ix_planned_route_stops_route_id", table_name="planned_route_stops")
    op.drop_table("planned_route_stops")
    op.drop_index("ix_planned_routes_status", table_name="planned_routes")
    op.drop_index("ix_planned_routes_route_name", table_name="planned_routes")
    op.drop_index("ix_planned_routes_route_code", table_name="planned_routes")
    op.drop_table("planned_routes")
