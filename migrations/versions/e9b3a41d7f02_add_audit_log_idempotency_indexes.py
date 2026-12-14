"""add_audit_log_idempotency_indexes

Revision ID: e9b3a41d7f02
Revises: d1f4c7a90e21
Create Date: 2026-12-14 11:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e9b3a41d7f02"
down_revision: Union[str, Sequence[str], None] = "d1f4c7a90e21"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add DB-level partial unique indexes backing refund idempotency and single-use HITL."""
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_logs_refund_idempotency
        ON audit_logs (org_id, (details->>'idempotency_key'))
        WHERE action = 'refund.issue' AND (details->>'idempotency_key') IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_logs_hitl_execution
        ON audit_logs (org_id, (details->>'execution_id'))
        WHERE action IN ('refund.approve', 'refund.reject')
          AND (details->>'execution_id') IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_logs_hitl_job
        ON audit_logs (org_id, (details->>'job_id'))
        WHERE action IN ('refund.approve', 'refund.reject')
          AND (details->>'job_id') IS NOT NULL
        """
    )


def downgrade() -> None:
    """Drop DB-level partial unique indexes on audit_logs."""
    op.execute("DROP INDEX IF EXISTS uq_audit_logs_hitl_job")
    op.execute("DROP INDEX IF EXISTS uq_audit_logs_hitl_execution")
    op.execute("DROP INDEX IF EXISTS uq_audit_logs_refund_idempotency")
