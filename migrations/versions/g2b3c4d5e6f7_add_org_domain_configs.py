"""add_org_domain_configs

Revision ID: g2b3c4d5e6f7
Revises: f1a2b3c4d5e6
Create Date: 2026-12-18 13:40:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "g2b3c4d5e6f7"
down_revision: Union[str, Sequence[str], None] = "a1b2c3d4e5f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create tenant-isolated org_domain_configs table with strict RLS."""
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS org_domain_configs (
            org_id UUID PRIMARY KEY REFERENCES organizations(id) ON DELETE CASCADE,
            organization_description TEXT NOT NULL DEFAULT '',
            business_domain VARCHAR(255) NOT NULL DEFAULT 'customer_support',
            supported_products JSONB NOT NULL DEFAULT '[]'::jsonb,
            supported_services JSONB NOT NULL DEFAULT '[]'::jsonb,
            allowed_support_topics JSONB NOT NULL DEFAULT '[]'::jsonb,
            supported_integrations JSONB NOT NULL DEFAULT '[]'::jsonb,
            permitted_operations JSONB NOT NULL DEFAULT '[]'::jsonb,
            customer_refusal_message TEXT NULL,
            staff_refusal_message TEXT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )

    op.execute("ALTER TABLE org_domain_configs ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE org_domain_configs FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON org_domain_configs;")
    op.execute(
        """
        CREATE POLICY tenant_isolation_policy ON org_domain_configs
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
                GRANT ALL PRIVILEGES ON TABLE org_domain_configs TO app_user;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    """Drop org_domain_configs table cleanly."""
    op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON org_domain_configs;")
    op.execute("DROP TABLE IF EXISTS org_domain_configs;")
