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
from app.models.audit import AuditLog
from app.schemas.audit import AuditLogResponse

router = APIRouter(prefix="/audit-logs", tags=["Audit Logs"])


@router.get("", response_model=list[AuditLogResponse], status_code=status.HTTP_200_OK)
async def list_audit_logs(
    action: Optional[str] = Query(None, description="Filter by exact action (e.g. refund.issue, user.update)"),
    resource_type: Optional[str] = Query(None, description="Filter by resource_type (e.g. invoices, roles, users)"),
    resource_id: Optional[uuid.UUID] = Query(None, description="Filter by target resource UUID"),
    actor_id: Optional[uuid.UUID] = Query(None, description="Filter by acting user UUID"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: UserContext = Depends(require_permission("role.manage")),
    db: AsyncSession = Depends(get_db),
) -> list[AuditLog]:
    """List immutable audit log entries within the caller's organization."""
    stmt = select(AuditLog).where(AuditLog.org_id == current_user.org_id)

    if action and action.strip():
        stmt = stmt.where(AuditLog.action == action.strip())
    if resource_type and resource_type.strip():
        stmt = stmt.where(AuditLog.resource_type == resource_type.strip())
    if resource_id is not None:
        stmt = stmt.where(AuditLog.resource_id == resource_id)
    if actor_id is not None:
        stmt = stmt.where(AuditLog.actor_id == actor_id)

    stmt = stmt.order_by(AuditLog.created_at.desc()).limit(limit).offset(offset)
    return list((await db.execute(stmt)).scalars().all())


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
