"""add_refund_approve_permission

Revision ID: d1f4c7a90e21
Revises: 34395bed5829
Create Date: 2026-12-11 15:00:00.000000

"""
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d1f4c7a90e21"
down_revision: Union[str, Sequence[str], None] = "34395bed5829"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REFUND_APPROVE_ID = str(uuid.uuid5(uuid.NAMESPACE_DNS, "perm-refund.approve"))


def upgrade() -> None:
    """Seed canonical 'refund.approve' permission separately from 'refund.issue'."""
    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            INSERT INTO permissions (id, slug, name, category, description, created_at)
            VALUES (:id, 'refund.approve', 'Approve High-Risk Refunds', 'billing',
                    'Approve or reject HITL refunds above threshold', NOW())
            ON CONFLICT (slug) DO NOTHING
            """
        ),
        {"id": REFUND_APPROVE_ID},
    )


def downgrade() -> None:
    """Remove 'refund.approve' permission."""
    conn = op.get_bind()
    conn.execute(sa.text("DELETE FROM permissions WHERE slug = 'refund.approve'"))
