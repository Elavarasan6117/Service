"""Route planner stops may be existing service locations as well as customers.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "planned_route_stops", "customer_id", existing_type=sa.Uuid(as_uuid=True), nullable=True
    )
    op.add_column(
        "planned_route_stops",
        sa.Column("service_location_id", sa.Uuid(as_uuid=True),
                  sa.ForeignKey("service_locations.id", ondelete="RESTRICT"), nullable=True),
    )
    op.create_index("ix_planned_route_stops_service_location_id", "planned_route_stops", ["service_location_id"])
    op.create_unique_constraint(
        "uq_planned_route_stops_service_location", "planned_route_stops", ["route_id", "service_location_id"]
    )
    op.create_check_constraint(
        "ck_planned_route_stops_one_target",
        "planned_route_stops",
        "(customer_id IS NULL) <> (service_location_id IS NULL)",
    )


def downgrade() -> None:
    op.execute("DELETE FROM planned_route_stops WHERE customer_id IS NULL")
    op.drop_constraint("ck_planned_route_stops_one_target", "planned_route_stops", type_="check")
    op.drop_constraint("uq_planned_route_stops_service_location", "planned_route_stops", type_="unique")
    op.drop_index("ix_planned_route_stops_service_location_id", table_name="planned_route_stops")
    op.drop_column("planned_route_stops", "service_location_id")
    op.alter_column(
        "planned_route_stops", "customer_id", existing_type=sa.Uuid(as_uuid=True), nullable=False
    )
