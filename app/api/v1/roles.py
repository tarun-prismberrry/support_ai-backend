"""
Roles and Permissions API Routes.
Provides full dynamic RBAC management (CONTRACTS.md Section 4).
Enforces system role immutability, tenant isolation, and Redis session invalidation.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.audit import record_audit_log
from app.core.database import get_db
from app.core.dependencies import (
    UserContext,
    invalidate_user_cache,
    require_permission,
)
from app.models.tenant import Permission, Role, RolePermission
from app.models.user import User
from app.schemas.role import (
    PermissionResponse,
    RoleCreate,
    RoleResponse,
    RoleUpdate,
)

router = APIRouter(tags=["Roles & Permissions"])


# ── Canonical Permissions Catalog ────────────────────────────────────────────

@router.get(
    "/permissions",
    response_model=list[PermissionResponse],
    status_code=status.HTTP_200_OK,
)
async def list_permissions(
    _current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> list[Permission]:
    """
    Retrieve all assignable system permissions grouped by category.
    Strictly guarded by 'role.manage' or administrative wildcard ('*').
    """
    stmt = select(Permission).order_by(Permission.category.asc(), Permission.slug.asc())
    result = await db.execute(stmt)
    return list(result.scalars().all())


# ── Dynamic Roles Management ─────────────────────────────────────────────────

@router.get(
    "/roles",
    response_model=list[RoleResponse],
    status_code=status.HTTP_200_OK,
)
async def list_roles(
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """
    List all dynamic and system roles belonging to the caller's organization.
    """
    stmt = (
        select(Role)
        .options(selectinload(Role.permissions))
        .where(Role.org_id == current_user.org_id)
        .order_by(Role.is_system.desc(), Role.name.asc())
    )
    result = await db.execute(stmt)
    roles = result.scalars().all()

    return [
        {
            "id": r.id,
            "org_id": r.org_id,
            "name": r.name,
            "description": r.description,
            "is_system": r.is_system,
            "permissions": r.permission_slugs,
            "created_at": r.created_at,
            "updated_at": r.updated_at,
        }
        for r in roles
    ]


@router.post(
    "/roles",
    response_model=RoleResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_role(
    payload: RoleCreate,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Create a custom dynamic role within the tenant organization.
    Validates all permission slugs against the canonical catalog.
    """
    role_name = payload.name.strip()

    # 1. Uniqueness check within the organization
    existing_stmt = select(Role.id).where(
        Role.org_id == current_user.org_id,
        Role.name == role_name,
    )
    existing_res = await db.execute(existing_stmt)
    if existing_res.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Role with name '{role_name}' already exists in this organization",
        )

    # 2. Validate permission slugs against canonical catalog
    slugs = list(set(payload.permission_slugs))
    perms_stmt = select(Permission).where(Permission.slug.in_(slugs))
    perms_res = await db.execute(perms_stmt)
    found_perms = list(perms_res.scalars().all())
    found_slugs = {p.slug for p in found_perms}

    missing_slugs = set(slugs) - found_slugs
    if missing_slugs:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid permission slug(s): {', '.join(sorted(missing_slugs))}",
        )

    # 3. Create role entity (always is_system = False for custom roles)
    new_role = Role(
        id=uuid.uuid4(),
        org_id=current_user.org_id,
        name=role_name,
        description=payload.description.strip() if payload.description else None,
        is_system=False,
    )
    db.add(new_role)
    await db.flush()

    # 4. Map permissions via junction table
    for perm in found_perms:
        db.add(RolePermission(role_id=new_role.id, permission_id=perm.id))

    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="role.create",
        resource_type="roles",
        resource_id=new_role.id,
        details={"name": new_role.name, "permissions": sorted(found_slugs)},
    )

    await db.commit()
    await db.refresh(new_role)

    return {
        "id": new_role.id,
        "org_id": new_role.org_id,
        "name": new_role.name,
        "description": new_role.description,
        "is_system": new_role.is_system,
        "permissions": sorted(found_slugs),
        "created_at": new_role.created_at,
        "updated_at": new_role.updated_at,
    }


@router.get(
    "/roles/{role_id}",
    response_model=RoleResponse,
    status_code=status.HTTP_200_OK,
)
async def get_role(
    role_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Retrieve details and permission slugs for a single role.
    """
    stmt = (
        select(Role)
        .options(selectinload(Role.permissions))
        .where(Role.id == role_id, Role.org_id == current_user.org_id)
    )
    result = await db.execute(stmt)
    role = result.scalar_one_or_none()

    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found")

    return {
        "id": role.id,
        "org_id": role.org_id,
        "name": role.name,
        "description": role.description,
        "is_system": role.is_system,
        "permissions": role.permission_slugs,
        "created_at": role.created_at,
        "updated_at": role.updated_at,
    }


@router.patch(
    "/roles/{role_id}",
    response_model=RoleResponse,
    status_code=status.HTTP_200_OK,
)
async def update_role(
    role_id: uuid.UUID,
    payload: RoleUpdate,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Update a custom dynamic role.
    System roles are protected and cannot be modified.
    Automatically invalidates cached sessions for all active users assigned to this role.
    """
    stmt = (
        select(Role)
        .options(selectinload(Role.permissions))
        .where(Role.id == role_id, Role.org_id == current_user.org_id)
    )
    result = await db.execute(stmt)
    role = result.scalar_one_or_none()

    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found")

    # Guard: System roles are immutable
    if role.is_system:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System roles are immutable and cannot be modified",
        )

    # 1. Update name if provided
    if payload.name:
        new_name = payload.name.strip()
        if new_name != role.name:
            dup_stmt = select(Role.id).where(
                Role.org_id == current_user.org_id,
                Role.name == new_name,
                Role.id != role.id,
            )
            dup_res = await db.execute(dup_stmt)
            if dup_res.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Role with name '{new_name}' already exists in this organization",
                )
            role.name = new_name

    # 2. Update description if provided
    if payload.description is not None:
        role.description = payload.description.strip() if payload.description else None

    # 3. Update permissions if provided
    if payload.permission_slugs is not None:
        new_slugs = list(set(payload.permission_slugs))
        perms_stmt = select(Permission).where(Permission.slug.in_(new_slugs))
        perms_res = await db.execute(perms_stmt)
        found_perms = list(perms_res.scalars().all())
        found_slugs = {p.slug for p in found_perms}

        missing_slugs = set(new_slugs) - found_slugs
        if missing_slugs:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid permission slug(s): {', '.join(sorted(missing_slugs))}",
            )

        # Atomic replacement: purge existing junction rows and insert new ones
        await db.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
        for perm in found_perms:
            db.add(RolePermission(role_id=role.id, permission_id=perm.id))

        # Invalidate Redis user session cache for all users assigned to this role
        user_ids_stmt = select(User.id).where(User.role_id == role.id)
        user_ids_res = await db.execute(user_ids_stmt)
        for user_id in user_ids_res.scalars().all():
            await invalidate_user_cache(user_id)

    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="role.update",
        resource_type="roles",
        resource_id=role.id,
        details={
            "name": role.name,
            "updated_name": payload.name is not None,
            "updated_description": payload.description is not None,
            "updated_permissions": sorted(new_slugs) if payload.permission_slugs is not None else None,
        },
    )

    await db.commit()
    await db.refresh(role)

    # Re-fetch permissions for serialization
    updated_role_stmt = (
        select(Role)
        .options(selectinload(Role.permissions))
        .where(Role.id == role.id)
    )
    refreshed = (await db.execute(updated_role_stmt)).scalar_one()

    return {
        "id": refreshed.id,
        "org_id": refreshed.org_id,
        "name": refreshed.name,
        "description": refreshed.description,
        "is_system": refreshed.is_system,
        "permissions": refreshed.permission_slugs,
        "created_at": refreshed.created_at,
        "updated_at": refreshed.updated_at,
    }


@router.delete(
    "/roles/{role_id}",
    status_code=status.HTTP_200_OK,
)
async def delete_role(
    role_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Delete a custom dynamic role.
    System roles cannot be deleted.
    Roles with active assigned users cannot be deleted (ON DELETE RESTRICT).
    """
    stmt = select(Role).where(Role.id == role_id, Role.org_id == current_user.org_id)
    result = await db.execute(stmt)
    role = result.scalar_one_or_none()

    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found")

    # Guard 1: System roles are protected
    if role.is_system:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System roles are protected and cannot be deleted",
        )

    # Guard 2: Cannot delete role if users are assigned
    count_stmt = select(func.count(User.id)).where(User.role_id == role.id)
    assigned_count = (await db.execute(count_stmt)).scalar() or 0
    if assigned_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot delete role with {assigned_count} active assigned user(s)",
        )

    role_name = role.name
    await db.delete(role)
    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="role.delete",
        resource_type="roles",
        resource_id=role_id,
        details={"name": role_name},
    )

    await db.commit()

    return {
        "status": "deleted",
        "role_id": str(role_id),
        "name": role_name,
    }
