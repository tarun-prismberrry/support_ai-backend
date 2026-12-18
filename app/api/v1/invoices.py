"""
Invoices & HITL Refund API Routes.
Thin HTTP adapter delegating billing, idempotency, and HITL logic to app.services.billing_service.
All financial mutations bypass Redis user cache and enforce live PostgreSQL authorization.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import (
    UserContext,
    get_current_user,
    require_permission_live,
)
from app.models.billing import Invoice
from app.schemas.billing import (
    ApproveRefundRequest,
    ApproveRefundResponse,
    InvoiceResponse,
    ReconcileRefundRequest,
    RefundHistoryItemResponse,
    RefundRequest,
    RefundResponse,
    RejectRefundRequest,
    RejectRefundResponse,
)
from app.schemas.pagination import PaginatedResponse
from app.services import billing_service
from app.services.billing_service import (
    BillingBadRequestError,
    BillingConflictError,
    BillingForbiddenError,
    BillingNotFoundError,
    BillingUnavailableError,
    BillingUnknownStateError,
)

router = APIRouter(prefix="/invoices", tags=["Invoices & Billing"])


@router.get("", response_model=PaginatedResponse[InvoiceResponse], status_code=status.HTTP_200_OK)
async def list_invoices(
    customer_id: Optional[uuid.UUID] = Query(None, description="Filter by customer ID (staff only)"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by invoice status"),
    ticket_id: Optional[uuid.UUID] = Query(None, description="Filter by linked ticket UUID"),
    query: Optional[str] = Query(None, description="Case-insensitive filter on product_name"),
    sort_order: str = Query("created_at_desc", description="created_at_desc | created_at_asc | amount_desc | amount_asc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[InvoiceResponse]:
    """List invoices for the caller's organization with cursor-based keyset pagination."""
    try:
        return await billing_service.list_invoices(
            db,
            org_id=current_user.org_id,
            user_id=current_user.user_id,
            permissions=current_user.permissions,
            customer_id=customer_id,
            status_filter=status_filter,
            ticket_id=ticket_id,
            query=query,
            sort_order=sort_order,
            cursor=cursor,
            page_size=page_size,
            limit=limit,
            include_total=include_total,
        )
    except BillingForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get(
    "/refund-history",
    response_model=PaginatedResponse[RefundHistoryItemResponse],
    status_code=status.HTTP_200_OK,
)
async def list_refund_history(
    customer_id: Optional[uuid.UUID] = Query(None, description="Filter by customer UUID (staff only)"),
    invoice_id: Optional[uuid.UUID] = Query(None, description="Filter by invoice UUID"),
    action: Optional[str] = Query(None, description="Filter by exact refund action (e.g. refund.issue)"),
    sort_order: str = Query("created_at_desc", description="created_at_desc | created_at_asc"),
    cursor: Optional[str] = Query(None, description="Opaque keyset pagination cursor"),
    page_size: Optional[int] = Query(None, ge=1),
    limit: Optional[int] = Query(None, ge=1),
    include_total: bool = Query(True),
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedResponse[RefundHistoryItemResponse]:
    """List paginated refund lifecycle audit history scoped to tenant and billing ownership."""
    try:
        return await billing_service.list_refund_history(
            db,
            org_id=current_user.org_id,
            user_id=current_user.user_id,
            permissions=current_user.permissions,
            customer_id=customer_id,
            invoice_id=invoice_id,
            action=action,
            sort_order=sort_order,
            cursor=cursor,
            page_size=page_size,
            limit=limit,
            include_total=include_total,
        )
    except BillingForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get("/{invoice_id}", response_model=InvoiceResponse, status_code=status.HTTP_200_OK)
async def get_invoice_details(
    invoice_id: uuid.UUID,
    current_user: UserContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Invoice:
    """Retrieve full details for a single invoice within tenant and ownership boundaries."""
    try:
        return await billing_service.get_invoice_details(
            db,
            org_id=current_user.org_id,
            user_id=current_user.user_id,
            permissions=current_user.permissions,
            invoice_id=invoice_id,
        )
    except BillingNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{invoice_id}/approve-refund",
    response_model=ApproveRefundResponse,
    status_code=status.HTTP_200_OK,
)
async def approve_refund(
    invoice_id: uuid.UUID,
    payload: ApproveRefundRequest,
    current_user: UserContext = Depends(require_permission_live("refund.approve")),
    db: AsyncSession = Depends(get_db),
) -> ApproveRefundResponse:
    """HITL Pre-Approval: Live-verified 'refund.approve' issues HMAC token and dispatches resume."""
    try:
        return await billing_service.approve_refund(
            db,
            org_id=current_user.org_id,
            approver_id=current_user.user_id,
            invoice_id=invoice_id,
            payload=payload,
        )
    except BillingNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except BillingForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except BillingConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except BillingUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except BillingBadRequestError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/{invoice_id}/reject-refund",
    response_model=RejectRefundResponse,
    status_code=status.HTTP_200_OK,
)
async def reject_refund(
    invoice_id: uuid.UUID,
    payload: RejectRefundRequest,
    current_user: UserContext = Depends(require_permission_live("refund.approve")),
    db: AsyncSession = Depends(get_db),
) -> RejectRefundResponse:
    """HITL Rejection: Live-verified 'refund.approve' rejects refund and notifies Orchestrator."""
    try:
        return await billing_service.reject_refund(
            db,
            org_id=current_user.org_id,
            approver_id=current_user.user_id,
            invoice_id=invoice_id,
            payload=payload,
        )
    except BillingNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except BillingForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except BillingConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except BillingUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post(
    "/{invoice_id}/refund",
    response_model=RefundResponse,
    status_code=status.HTTP_200_OK,
)
async def issue_refund(
    invoice_id: uuid.UUID,
    payload: RefundRequest,
    current_user: UserContext = Depends(require_permission_live("refund.issue")),
    db: AsyncSession = Depends(get_db),
) -> RefundResponse:
    """Execute refund with live RBAC verification, idempotency, row lock, and HITL HMAC check."""
    try:
        return await billing_service.issue_refund(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            invoice_id=invoice_id,
            payload=payload,
            actor_is_super_admin="*" in current_user.permissions,
        )
    except BillingNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except BillingForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": str(exc)} if exc.code != "FORBIDDEN" else str(exc),
        ) from exc
    except BillingConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except BillingUnknownStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BillingBadRequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.post(
    "/{invoice_id}/reconcile-refund",
    response_model=RefundResponse,
    status_code=status.HTTP_200_OK,
)
async def reconcile_refund(
    invoice_id: uuid.UUID,
    payload: ReconcileRefundRequest,
    current_user: UserContext = Depends(require_permission_live("refund.approve")),
    db: AsyncSession = Depends(get_db),
) -> RefundResponse:
    """Reconcile an uncertain/timed-out refund attempt with the payment provider."""
    try:
        return await billing_service.reconcile_refund(
            db,
            org_id=current_user.org_id,
            actor_id=current_user.user_id,
            invoice_id=invoice_id,
            payload=payload,
        )
    except BillingNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except BillingConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except BillingUnknownStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except BillingBadRequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
