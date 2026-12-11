"""
Internal Service-to-Service API Routes (/api/v1/internal/*).
Authenticated via X-Internal-Service-Key (zero raw user JWTs required) and
live PostgreSQL RBAC re-verification for Orchestrator/MCP financial mutations.
"""

from __future__ import annotations

import hmac
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.dependencies import resolve_live_user_by_id
from app.schemas.billing import InternalRefundRequest, RefundRequest, RefundResponse
from app.services import billing_service
from app.services.billing_service import (
    BillingBadRequestError,
    BillingForbiddenError,
    BillingNotFoundError,
)

settings = get_settings()
router = APIRouter(prefix="/internal", tags=["Internal Service Endpoints"])


def verify_internal_service_key(
    x_internal_service_key: Optional[str] = Header(default=None, alias="X-Internal-Service-Key"),
) -> None:
    """Authenticate internal microservice requests using constant-time key comparison."""
    if not x_internal_service_key or not hmac.compare_digest(
        x_internal_service_key,
        settings.INTERNAL_SERVICE_KEY,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing internal service credential",
        )


@router.post(
    "/invoices/{invoice_id}/refund",
    response_model=RefundResponse,
    status_code=status.HTTP_200_OK,
)
async def internal_issue_refund(
    invoice_id: uuid.UUID,
    payload: InternalRefundRequest,
    _auth: None = Depends(verify_internal_service_key),
    db: AsyncSession = Depends(get_db),
) -> RefundResponse:
    """
    Execute an MCP/Orchestrator-delegated refund after live PostgreSQL verification
    of actor active status, org membership, and current 'refund.issue' permission.
    """
    actor = await resolve_live_user_by_id(
        db,
        user_uuid=payload.actor_id,
        expected_org_id=payload.org_id,
    )
    if not actor.has_permission("refund.issue"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: actor lacks live 'refund.issue' permission",
        )

    refund_payload = RefundRequest(
        amount=payload.amount,
        reason=payload.reason,
        idempotency_key=payload.idempotency_key,
        approval_token=payload.approval_token,
    )
    try:
        return await billing_service.issue_refund(
            db,
            org_id=actor.org_id,
            actor_id=actor.user_id,
            invoice_id=invoice_id,
            payload=refund_payload,
            actor_is_super_admin="*" in actor.permissions,
        )
    except BillingNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except BillingForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except BillingBadRequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
