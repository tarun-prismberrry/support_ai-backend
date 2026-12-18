"""add_keyset_pagination_indexes

Revision ID: h3c4d5e6f7a8
Revises: g2b3c4d5e6f7
Create Date: 2026-12-18 16:05:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "h3c4d5e6f7a8"
down_revision: Union[str, Sequence[str], None] = "g2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX_DEFINITIONS: list[tuple[str, str]] = [
    (
        "ix_tickets_org_created_id",
        "ON tickets (org_id, created_at DESC, id DESC)",
    ),
    (
        "ix_tickets_org_status_created_id",
        "ON tickets (org_id, status, created_at DESC, id DESC)",
    ),
    (
        "ix_tickets_org_priority_created_id",
        "ON tickets (org_id, priority, created_at DESC, id DESC)",
    ),
    (
        "ix_tickets_org_category_created_id",
        "ON tickets (org_id, category, created_at DESC, id DESC)",
    ),
    (
        "ix_tickets_org_customer_created_id",
        "ON tickets (org_id, customer_id, created_at DESC, id DESC)",
    ),
    (
        "ix_tickets_org_agent_created_id",
        "ON tickets (org_id, assigned_agent_id, created_at DESC, id DESC)",
    ),
    (
        "ix_tickets_org_updated_id",
        "ON tickets (org_id, updated_at DESC, id DESC)",
    ),
    (
        "ix_ticket_messages_org_ticket_created_id",
        "ON ticket_messages (org_id, ticket_id, created_at ASC, id ASC)",
    ),
    (
        "ix_ticket_notes_org_ticket_created_id",
        "ON ticket_notes (org_id, ticket_id, created_at DESC, id DESC)",
    ),
    (
        "ix_invoices_org_created_id",
        "ON invoices (org_id, created_at DESC, id DESC)",
    ),
    (
        "ix_invoices_org_customer_created_id",
        "ON invoices (org_id, customer_id, created_at DESC, id DESC)",
    ),
    (
        "ix_invoices_org_status_created_id",
        "ON invoices (org_id, status, created_at DESC, id DESC)",
    ),
    (
        "ix_customers_org_created_id",
        "ON customers (org_id, created_at DESC, id DESC)",
    ),
    (
        "ix_users_org_created_id",
        "ON users (org_id, created_at DESC, id DESC)",
    ),
    (
        "ix_audit_logs_org_created_id",
        "ON audit_logs (org_id, created_at DESC, id DESC)",
    ),
    (
        "ix_audit_logs_org_action_created_id",
        "ON audit_logs (org_id, action, created_at DESC, id DESC)",
    ),
    (
        "ix_audit_logs_org_resource_created_id",
        "ON audit_logs (org_id, resource_type, resource_id, created_at DESC, id DESC)",
    ),
    (
        "ix_kb_articles_org_created_id",
        "ON knowledge_base_articles (org_id, created_at DESC, id DESC)",
    ),
    (
        "ix_kb_articles_org_access_created_id",
        "ON knowledge_base_articles (org_id, access_level, created_at DESC, id DESC)",
    ),
    (
        "ix_kb_articles_org_doc_chunk_id",
        "ON knowledge_base_articles (org_id, document_id, chunk_index ASC, id ASC)",
    ),
]


def upgrade() -> None:
    """Create composite tenant-scoped keyset pagination indexes across large tables."""
    for name, clause in INDEX_DEFINITIONS:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} {clause};")


def downgrade() -> None:
    """Remove composite keyset pagination indexes cleanly."""
    for name, _ in reversed(INDEX_DEFINITIONS):
        op.execute(f"DROP INDEX IF EXISTS {name};")
