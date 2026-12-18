"""
Audit Logs Inspection API Routes (/api/v1/audit-logs).
Read-only access to immutable compliance logs, guarded by role.manage and PostgreSQL RLS.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import UserContext, require_permission
from app.core.pagination import (
    SortColumnSpec,
    build_user_scope_hash,
    canonicalize_filters,
    paginate_keyset_query,
    resolve_page_size,
    validate_sort_order,
)
from app.models.audit import AuditLog
from app.schemas.audit import AuditLogResponse
from app.schemas.pagination import PaginatedResponse

router = APIRouter(prefix="/audit-logs", tags=["Audit Logs"])

AUDIT_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "created_at_desc": [
        SortColumnSpec(AuditLog.created_at, descending=True, kind="datetime"),
        SortColumnSpec(AuditLog.id, descending=True, kind="uuid"),
    ],
    "created_at_asc": [
        SortColumnSpec(AuditLog.created_at, descending=False, kind="datetime"),
        SortColumnSpec(AuditLog.id, descending=False, kind="uuid"),
    ],
}


@router.get("", response_model=PaginatedResponse[AuditLogResponse], status_code=status.HTTP_200_OK)
async def list_audit_logs(
    action: Optional[str] = Query(None, description="Filter by exact action (e.g. refund.issue, user.update)"),
    resource_type: Optional[str] = Query(None, description="Filter by resource_type (e.g. invoices, roles, users)"),
    resource_id: Optional[uuid.UUID] = Query(None, description="Filter by target resource UUID"),
    actor_id: Optional[uuid.UUID] = Query(None, description="Filter by acting user UUID"),
    sort_order: str = Query("created_at_desc", description="created_at_desc | created_at_asc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[AuditLogResponse]:
    """List immutable audit log entries within the caller's organization with keyset pagination."""
    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, AUDIT_SORT_SPECS)
    sort_specs = AUDIT_SORT_SPECS[validated_sort]

    stmt = select(AuditLog).where(AuditLog.org_id == current_user.org_id)
    if action and action.strip():
        stmt = stmt.where(AuditLog.action == action.strip())
    if resource_type and resource_type.strip():
        stmt = stmt.where(AuditLog.resource_type == resource_type.strip())
    if resource_id is not None:
        stmt = stmt.where(AuditLog.resource_id == resource_id)
    if actor_id is not None:
        stmt = stmt.where(AuditLog.actor_id == actor_id)

    applied_filters = canonicalize_filters(
        {
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "actor_id": actor_id,
        }
    )
    scope_hash = build_user_scope_hash(current_user, relevant_permissions=("role.manage",))
    return await paginate_keyset_query(
        db=db,
        base_stmt=stmt,
        resource="audit_logs",
        org_id=current_user.org_id,
        user_id=current_user.user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters=applied_filters,
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        key_extractor=lambda row: [row.created_at, row.id],
        item_serializer=lambda row: AuditLogResponse.model_validate(row),
    )


@router.get("/{audit_id}", response_model=AuditLogResponse, status_code=status.HTTP_200_OK)
async def get_audit_log(
    audit_id: uuid.UUID,
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> AuditLog:
    """Retrieve a single audit log entry within the caller's organization."""
    stmt = select(AuditLog).where(
        AuditLog.id == audit_id,
        AuditLog.org_id == current_user.org_id,
    )
    entry = (await db.execute(stmt)).scalar_one_or_none()
    if not entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Audit log entry not found in this organization",
        )
    return entry
