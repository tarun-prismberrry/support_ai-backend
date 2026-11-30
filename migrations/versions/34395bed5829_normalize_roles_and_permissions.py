"""normalize_roles_and_permissions

Revision ID: 34395bed5829
Revises: b71e33cfa5d2
Create Date: 2026-11-30 10:09:19.841129

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '34395bed5829'
down_revision: Union[str, Sequence[str], None] = 'b71e33cfa5d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CANONICAL_PERMISSIONS = [
    {"slug": "*", "name": "Wildcard Access", "category": "admin", "description": "Full administrative wildcard privileges across all services"},
    {"slug": "ticket.read:org", "name": "Read All Org Tickets", "category": "tickets", "description": "View all support tickets within the organization"},
    {"slug": "ticket.read:own", "name": "Read Own Tickets", "category": "tickets", "description": "View support tickets submitted by caller"},
    {"slug": "ticket.write:org", "name": "Manage All Org Tickets", "category": "tickets", "description": "Create or edit tickets across the organization"},
    {"slug": "ticket.write:own", "name": "Manage Own Tickets", "category": "tickets", "description": "Create or edit tickets submitted by caller"},
    {"slug": "ticket.status:update", "name": "Update Ticket Status", "category": "tickets", "description": "Transition ticket lifecycle state"},
    {"slug": "ticket.note:read", "name": "Read Private Staff Notes", "category": "tickets", "description": "Read internal whispers on tickets"},
    {"slug": "ticket.note:write", "name": "Write Private Staff Notes", "category": "tickets", "description": "Create internal whispers on tickets"},
    {"slug": "refund.issue", "name": "Issue Invoices / Refunds", "category": "billing", "description": "Execute financial refunds and invoice management"},
    {"slug": "kb.read:public", "name": "Read Public KB", "category": "kb", "description": "Access tier for public knowledge base articles"},
    {"slug": "kb.read:internal_staff", "name": "Read Internal Staff KB", "category": "kb", "description": "Access tier for internal staff knowledge base articles"},
    {"slug": "kb.read:admin_only", "name": "Read Admin KB", "category": "kb", "description": "Access tier for administrative knowledge base articles"},
    {"slug": "role.manage", "name": "Manage Roles & Permissions", "category": "roles", "description": "Create, edit, and assign custom tenant roles"},
]


def upgrade() -> None:
    """
    Normalizes Dynamic RBAC architecture:
    1. Creates canonical 'permissions' table.
    2. Creates 'role_permissions' junction table (M:N).
    3. Seeds canonical permissions.
    4. Migrates existing roles.permissions JSONB array to role_permissions.
    5. Drops JSONB permissions column from roles.
    6. Configures app_user grants and Row-Level Security (RLS) on role_permissions.
    """
    # 1. Create permissions table
    op.create_table(
        'permissions',
        sa.Column('id', sa.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('slug', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('category', sa.String(length=32), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_permissions'),
        sa.UniqueConstraint('slug', name='uq_permissions_slug'),
    )
    op.create_index('ix_permissions_id', 'permissions', ['id'], unique=False)
    op.create_index('ix_permissions_slug', 'permissions', ['slug'], unique=True)
    op.create_index('ix_permissions_category', 'permissions', ['category'], unique=False)

    # 2. Create role_permissions junction table
    op.create_table(
        'role_permissions',
        sa.Column('role_id', sa.UUID(as_uuid=True), nullable=False),
        sa.Column('permission_id', sa.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['permission_id'], ['permissions.id'], name='fk_role_permissions_permission_id_permissions', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['role_id'], ['roles.id'], name='fk_role_permissions_role_id_roles', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('role_id', 'permission_id', name='pk_role_permissions'),
    )

    # 3. Seed canonical permissions
    permissions_table = sa.table(
        'permissions',
        sa.column('slug', sa.String),
        sa.column('name', sa.String),
        sa.column('category', sa.String),
        sa.column('description', sa.Text),
    )
    op.bulk_insert(permissions_table, CANONICAL_PERMISSIONS)

    # 4. Data Migration: copy any non-canonical slugs from roles.permissions into permissions table
    op.execute("""
        INSERT INTO permissions (slug, name, category, description)
        SELECT DISTINCT
            perm_slug,
            perm_slug,
            'custom',
            'Migrated custom permission from role JSONB'
        FROM roles r
        CROSS JOIN LATERAL jsonb_array_elements_text(r.permissions) AS perm_slug
        WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE permissions.slug = perm_slug);
    """)

    # 5. Data Migration: populate role_permissions from existing roles.permissions JSONB array
    op.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id
        FROM roles r
        CROSS JOIN LATERAL jsonb_array_elements_text(r.permissions) AS perm_slug
        JOIN permissions p ON p.slug = perm_slug
        ON CONFLICT DO NOTHING;
    """)

    # 6. Drop legacy JSONB column from roles
    op.drop_column('roles', 'permissions')

    # 7. Grant privileges to non-superuser app_user
    op.execute("GRANT ALL PRIVILEGES ON permissions TO app_user;")
    op.execute("GRANT ALL PRIVILEGES ON role_permissions TO app_user;")

    # 8. Row-Level Security on role_permissions junction table
    op.execute("ALTER TABLE role_permissions ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE role_permissions FORCE ROW LEVEL SECURITY;")
    op.execute("""
        CREATE POLICY role_permissions_isolation_policy ON role_permissions
        FOR ALL
        USING (
            EXISTS (
                SELECT 1 FROM roles 
                WHERE roles.id = role_permissions.role_id 
                AND (roles.is_system = TRUE OR roles.org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)
            )
        )
        WITH CHECK (
            EXISTS (
                SELECT 1 FROM roles 
                WHERE roles.id = role_permissions.role_id 
                AND roles.org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid
            )
        );
    """)


def downgrade() -> None:
    """
    Reverts normalized RBAC back to JSONB permissions on roles.
    """
    # 1. Add back permissions JSONB column on roles
    op.add_column('roles', sa.Column('permissions', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")))

    # 2. Backfill roles.permissions from role_permissions junction table
    op.execute("""
        UPDATE roles r
        SET permissions = COALESCE(
            (
                SELECT jsonb_agg(p.slug)
                FROM role_permissions rp
                JOIN permissions p ON p.id = rp.permission_id
                WHERE rp.role_id = r.id
            ),
            '[]'::jsonb
        );
    """)

    # 3. Drop RLS policy from role_permissions
    op.execute("DROP POLICY IF EXISTS role_permissions_isolation_policy ON role_permissions;")
    op.execute("ALTER TABLE role_permissions NO FORCE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE role_permissions DISABLE ROW LEVEL SECURITY;")

    # 4. Drop role_permissions junction table
    op.drop_table('role_permissions')

    # 5. Drop permissions table and indexes
    op.drop_index('ix_permissions_category', table_name='permissions')
    op.drop_index('ix_permissions_slug', table_name='permissions')
    op.drop_index('ix_permissions_id', table_name='permissions')
    op.drop_table('permissions')
