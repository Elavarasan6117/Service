"""Deactivate the seeded Guindy demo location.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE service_locations
        SET status = 'INACTIVE', updated_at = CURRENT_TIMESTAMP
        WHERE service_code = 'SRV-GUI-001'
          AND location_name = 'Guindy Stores'
          AND latitude = 13.0067
          AND longitude = 80.2206
          AND status = 'ACTIVE'
        """
    )


def downgrade() -> None:
    # Deliberately do not reactivate a location that an operator may have
    # independently deactivated after this migration ran.
    pass
