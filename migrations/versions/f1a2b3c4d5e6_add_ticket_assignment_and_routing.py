"""add_ticket_assignment_and_routing

Revision ID: f1a2b3c4d5e6
Revises: e9b3a41d7f02
Create Date: 2026-12-15 10:40:00.000000

"""
from typing import Sequence, Union
import uuid

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f1a2b3c4d5e6"
down_revision: Union[str, Sequence[str], None] = "e9b3a41d7f02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add agent availability columns, org routing settings/state tables, and RLS policies."""
    op.execute(
        """
        ALTER TABLE users
        ADD COLUMN IF NOT EXISTS is_available BOOLEAN NOT NULL DEFAULT true
        """
    )
    op.execute(
        """
        ALTER TABLE users
        ADD COLUMN IF NOT EXISTS max_active_tickets INTEGER NULL DEFAULT NULL
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_users_max_active_tickets_positive'
            ) THEN
                ALTER TABLE users
                ADD CONSTRAINT ck_users_max_active_tickets_positive
                CHECK (max_active_tickets IS NULL OR max_active_tickets >= 1);
            END IF;
        END
        $$;
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS org_routing_settings (
            org_id UUID PRIMARY KEY REFERENCES organizations(id) ON DELETE CASCADE,
            auto_assign_enabled BOOLEAN NOT NULL DEFAULT true,
            strategy VARCHAR(32) NOT NULL DEFAULT 'round_robin',
            assign_on_escalation_only BOOLEAN NOT NULL DEFAULT false,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_org_routing_strategy CHECK (strategy IN ('round_robin', 'least_loaded'))
        )
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS org_routing_state (
            org_id UUID PRIMARY KEY REFERENCES organizations(id) ON DELETE CASCADE,
            last_assigned_agent_id UUID NULL REFERENCES users(id) ON DELETE SET NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )

    for table in ("org_routing_settings", "org_routing_state"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_policy ON {table};")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_policy ON {table}
            FOR ALL
            USING (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)
            WITH CHECK (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid);
            """
        )

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'app_user') THEN
                GRANT ALL PRIVILEGES ON TABLE org_routing_settings, org_routing_state TO app_user;
            END IF;
        END
        $$;
        """
    )

    perm_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "perm-org.settings:write"))
    op.execute(
        f"""
        INSERT INTO permissions (id, slug, name, category, description, created_at)
        VALUES (
            '{perm_id}'::uuid,
            'org.settings:write',
            'Manage Organization Routing Settings',
            'admin',
            'Configure ticket auto-assignment and routing strategy',
            now()
        )
        ON CONFLICT (slug) DO NOTHING
        """
    )


def downgrade() -> None:
    """Remove routing tables, policies, and agent availability columns."""
    for table in ("org_routing_state", "org_routing_settings"):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_policy ON {table};")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;")
        op.execute(f"DROP TABLE IF EXISTS {table};")

    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS ck_users_max_active_tickets_positive;")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS max_active_tickets;")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS is_available;")
