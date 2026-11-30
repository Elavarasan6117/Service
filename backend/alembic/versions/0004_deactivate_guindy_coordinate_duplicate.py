"""Deactivate any remaining Guindy demo service marker at its fixed point.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-30
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0003 matched the original demo row by code and name. This catches a
    # duplicate or renamed copy of the same hard-coded demo point without
    # affecting other Guindy locations.
    op.execute(
        """
        UPDATE service_locations
        SET status = 'INACTIVE', updated_at = CURRENT_TIMESTAMP
        WHERE status = 'ACTIVE'
          AND ABS(latitude - 13.0067) < 0.00001
          AND ABS(longitude - 80.2206) < 0.00001
        """
    )


def downgrade() -> None:
    # Keep operator-controlled location status changes intact.
    pass
