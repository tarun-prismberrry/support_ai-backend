"""add_kb_write_delete_permissions

Revision ID: a1b2c3d4e5f7
Revises: f1a2b3c4d5e6
Create Date: 2026-12-15 12:45:00.000000

"""
from typing import Sequence, Union
import uuid

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f7"
down_revision: Union[str, Sequence[str], None] = "f1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Seed canonical kb.write and kb.delete permissions."""
    perms = [
        (
            str(uuid.uuid5(uuid.NAMESPACE_DNS, "perm-kb.write")),
            "kb.write",
            "Manage Knowledge Base Ingestion",
            "kb",
            "Upload, ingest, and replace Knowledge Base documents",
        ),
        (
            str(uuid.uuid5(uuid.NAMESPACE_DNS, "perm-kb.delete")),
            "kb.delete",
            "Delete Knowledge Base Documents",
            "kb",
            "Delete Knowledge Base documents and chunks",
        ),
    ]
    for perm_id, slug, name, category, desc in perms:
        op.execute(
            f"""
            INSERT INTO permissions (id, slug, name, category, description, created_at)
            VALUES (
                '{perm_id}'::uuid,
                '{slug}',
                '{name}',
                '{category}',
                '{desc}',
                now()
            )
            ON CONFLICT (slug) DO NOTHING
            """
        )


def downgrade() -> None:
    """Remove kb.write and kb.delete permissions."""
    op.execute("DELETE FROM permissions WHERE slug IN ('kb.write', 'kb.delete');")
