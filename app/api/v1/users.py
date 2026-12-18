"""
Admin User Management API Routes (/api/v1/users).
Enforces tenant isolation ('users' has no RLS), role.manage RBAC,
Redis cache invalidation on role/status changes, and immutable audit logging.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.audit import record_audit_log
from app.core.database import get_db
from app.core.dependencies import (
    UserContext,
    get_current_user,
    invalidate_user_cache,
    require_permission,
)
from app.core.pagination import (
    SortColumnSpec,
    build_user_scope_hash,
    canonicalize_filters,
    paginate_keyset_query,
    resolve_page_size,
    validate_sort_order,
)
from app.core.security import hash_password
from app.models.tenant import Role
from app.models.user import Customer, User
from app.schemas.pagination import PaginatedResponse
from app.schemas.user import (
    AgentAvailabilityUpdate,
    AgentSummaryResponse,
    UserCreate,
    UserResponse,
    UserUpdate,
)
from app.services.ticket_assignment_service import (
    AssignmentForbiddenError,
    AssignmentNotFoundError,
    list_eligible_agents,
    update_my_availability,
)

router = APIRouter(prefix="/users", tags=["Users"])


def _serialize_user(user: User) -> dict[str, Any]:
    """Serialize a User ORM instance with preloaded role and optional customer link."""
    return {
        "id": user.id,
        "org_id": user.org_id,
        "role_id": user.role_id,
        "role_name": user.role.name if user.role else "",
        "email": user.email,
        "full_name": user.full_name,
        "is_active": user.is_active,
        "is_available": user.is_available,
        "max_active_tickets": user.max_active_tickets,
        "customer_id": user.customer.id if user.customer else None,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
    }


async def _get_org_role_or_404(
    db: AsyncSession,
    org_id: uuid.UUID,
    role_id: uuid.UUID,
) -> Role:
    """Resolve a role strictly within the caller's organization."""
    stmt = select(Role).where(Role.id == role_id, Role.org_id == org_id)
    role = (await db.execute(stmt)).scalar_one_or_none()
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Role not found in this organization",
        )
    return role


async def _get_org_user_or_404(
    db: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
) -> User:
    """Resolve a user strictly within the caller's organization."""
    stmt = (
        select(User)
        .options(selectinload(User.role), selectinload(User.customer))
        .execution_options(populate_existing=True)
        .where(User.id == user_id, User.org_id == org_id)
    )
    user = (await db.execute(stmt)).scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found in this organization",
        )
    return user


USER_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "created_at_desc": [
        SortColumnSpec(User.created_at, descending=True, kind="datetime"),
        SortColumnSpec(User.id, descending=True, kind="uuid"),
    ],
    "created_at_asc": [
        SortColumnSpec(User.created_at, descending=False, kind="datetime"),
        SortColumnSpec(User.id, descending=False, kind="uuid"),
    ],
    "name_asc": [
        SortColumnSpec(User.full_name, descending=False, kind="str"),
        SortColumnSpec(User.id, descending=False, kind="uuid"),
    ],
}


@router.get("", response_model=PaginatedResponse[UserResponse], status_code=status.HTTP_200_OK)
async def list_users(
    query: Optional[str] = Query(None, description="Case-insensitive filter by email or full_name"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    role_id: Optional[uuid.UUID] = Query(None, description="Filter by assigned role UUID"),
    sort_order: str = Query("created_at_desc", description="created_at_desc | created_at_asc | name_asc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[UserResponse]:
    """List users belonging to the caller's organization with cursor-based keyset pagination."""
    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, USER_SORT_SPECS)
    sort_specs = USER_SORT_SPECS[validated_sort]

    stmt = (
        select(User)
        .options(selectinload(User.role), selectinload(User.customer))
        .where(User.org_id == current_user.org_id)
    )
    if is_active is not None:
        stmt = stmt.where(User.is_active.is_(is_active))
    if role_id is not None:
        stmt = stmt.where(User.role_id == role_id)
    if query and query.strip():
        pattern = f"%{query.strip()}%"
        stmt = stmt.where(or_(User.email.ilike(pattern), User.full_name.ilike(pattern)))

    applied_filters = canonicalize_filters(
        {
            "query": query,
            "is_active": is_active,
            "role_id": role_id,
        }
    )
    scope_hash = build_user_scope_hash(current_user, relevant_permissions=("role.manage",))
    sort_attr = "full_name" if validated_sort == "name_asc" else "created_at"
    return await paginate_keyset_query(
        db=db,
        base_stmt=stmt,
        resource="users",
        org_id=current_user.org_id,
        user_id=current_user.user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters=applied_filters,
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        key_extractor=lambda row: [getattr(row, sort_attr), row.id],
        item_serializer=lambda row: UserResponse.model_validate(_serialize_user(row)),
    )


@router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Provision a new user account in the caller's organization and record an audit log."""
    normalized_email = payload.email.strip().lower()

    dup_stmt = select(User.id).where(
        User.org_id == current_user.org_id,
        User.email == normalized_email,
    )
    if (await db.execute(dup_stmt)).scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"User with email '{normalized_email}' already exists in this organization",
        )

    role = await _get_org_role_or_404(db, current_user.org_id, payload.role_id)

    linked_customer: Optional[Customer] = None
    if payload.customer_id is not None:
        cust_stmt = select(Customer).where(
            Customer.id == payload.customer_id,
            Customer.org_id == current_user.org_id,
        )
        linked_customer = (await db.execute(cust_stmt)).scalar_one_or_none()
        if not linked_customer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Customer not found in this organization",
            )
        if linked_customer.user_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer profile is already linked to another user",
            )

    new_user = User(
        id=uuid.uuid4(),
        org_id=current_user.org_id,
        role_id=role.id,
        email=normalized_email,
        hashed_password=hash_password(payload.password),
        full_name=payload.full_name.strip(),
        is_active=payload.is_active,
    )
    db.add(new_user)
    await db.flush()

    if linked_customer is not None:
        linked_customer.user_id = new_user.id

    record_audit_log(
        db,
        org_id=current_user.org_id,
        actor_id=current_user.user_id,
        action="user.create",
        resource_type="users",
        resource_id=new_user.id,
        details={
            "email": normalized_email,
            "role_id": str(role.id),
            "role_name": role.name,
            "is_active": new_user.is_active,
            "customer_id": str(linked_customer.id) if linked_customer else None,
        },
    )

    await db.commit()
    created = await _get_org_user_or_404(db, current_user.org_id, new_user.id)
    return _serialize_user(created)


@router.get("/agents", response_model=list[AgentSummaryResponse], status_code=status.HTTP_200_OK)
async def list_assignable_agents(
    available_only: bool = Query(False, description="When true, include only currently available agents"),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """List active staff agents in the caller's org along with live active ticket counts."""
    if not (current_user.has_permission("ticket.read:org") or current_user.has_permission("role.manage")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: missing required permission 'ticket.read:org'",
        )
    return await list_eligible_agents(
        db,
        org_id=current_user.org_id,
        available_only=available_only,
    )


@router.patch("/me/availability", response_model=UserResponse, status_code=status.HTTP_200_OK)
async def patch_my_availability(
    payload: AgentAvailabilityUpdate,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Allow an authenticated staff agent to toggle availability and max active ticket limit."""
    if current_user.customer_id is not None or not (
        current_user.has_permission("ticket.write:org") or current_user.has_permission("ticket.read:org")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only staff agents can update ticket routing availability",
        )
    try:
        updated = await update_my_availability(
            db,
            org_id=current_user.org_id,
            user_id=current_user.user_id,
            is_available=payload.is_available,
            max_active_tickets=payload.max_active_tickets,
            update_max_active="max_active_tickets" in payload.model_fields_set,
        )
    except AssignmentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AssignmentForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    await invalidate_user_cache(current_user.user_id)
    return _serialize_user(updated)


@router.get("/{user_id}", response_model=UserResponse, status_code=status.HTTP_200_OK)
async def get_user(
    user_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve a single user within the caller's organization."""
    user = await _get_org_user_or_404(db, current_user.org_id, user_id)
    return _serialize_user(user)


@router.patch("/{user_id}", response_model=UserResponse, status_code=status.HTTP_200_OK)
async def update_user(
    user_id: uuid.UUID,
    payload: UserUpdate,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Update a user's name, role assignment, or active status.
    Invalidates Redis session cache immediately and appends an audit log entry.
    """
    user = await _get_org_user_or_404(db, current_user.org_id, user_id)

    if payload.is_active is False and user.id == current_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot deactivate your own account",
        )

    changes: dict[str, Any] = {}
    if payload.full_name is not None:
        cleaned_name = payload.full_name.strip()
        if cleaned_name != user.full_name:
            changes["full_name"] = {"from": user.full_name, "to": cleaned_name}
            user.full_name = cleaned_name

    if payload.role_id is not None and payload.role_id != user.role_id:
        new_role = await _get_org_role_or_404(db, current_user.org_id, payload.role_id)
        changes["role_id"] = {"from": str(user.role_id), "to": str(new_role.id)}
        changes["role_name"] = new_role.name
        user.role_id = new_role.id

    if payload.is_active is not None and payload.is_active != user.is_active:
        changes["is_active"] = {"from": user.is_active, "to": payload.is_active}
        user.is_active = payload.is_active

    if changes:
        record_audit_log(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            action="user.update",
            resource_type="users",
            resource_id=user.id,
            details=changes,
        )

    await db.commit()
    await invalidate_user_cache(user.id)

    refreshed = await _get_org_user_or_404(db, current_user.org_id, user.id)
    return _serialize_user(refreshed)
