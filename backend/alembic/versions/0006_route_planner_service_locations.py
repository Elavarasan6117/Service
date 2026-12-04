"""Route planner endpoints may reference existing service locations.

Adds two nullable reference columns. Nothing existing is altered.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "planned_routes",
        sa.Column("start_service_location_id", sa.Uuid(as_uuid=True),
                  sa.ForeignKey("service_locations.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column(
        "planned_routes",
        sa.Column("end_service_location_id", sa.Uuid(as_uuid=True),
                  sa.ForeignKey("service_locations.id", ondelete="SET NULL"), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("planned_routes", "end_service_location_id")
    op.drop_column("planned_routes", "start_service_location_id")
