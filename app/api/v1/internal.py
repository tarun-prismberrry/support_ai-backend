"""
Internal Service-to-Service API Routes (/api/v1/internal/*).
Authenticated via HMAC-SHA256 timestamped request signing (zero raw secrets or user JWTs
on the wire) plus live PostgreSQL RBAC re-verification for MCP/Orchestrator mutations.
"""

from __future__ import annotations

import hmac
import time
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.dependencies import resolve_live_user_by_id
from app.core.redis import get_redis_client
from app.core.security import build_internal_signature
from app.schemas.billing import InternalRefundRequest, RefundRequest, RefundResponse
from app.services import billing_service
from app.services.billing_service import (
    BillingBadRequestError,
    BillingConflictError,
    BillingForbiddenError,
    BillingNotFoundError,
    BillingUnknownStateError,
)

settings = get_settings()
router = APIRouter(prefix="/internal", tags=["Internal Service Endpoints"])


async def verify_internal_service_signature(
    request: Request,
    x_service_id: Optional[str] = Header(default=None, alias="X-Service-Id"),
    x_timestamp: Optional[str] = Header(default=None, alias="X-Timestamp"),
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-ID"),
    x_service_signature: Optional[str] = Header(default=None, alias="X-Service-Signature"),
) -> str:
    """
    Verify timestamped HMAC-SHA256 service signature and enforce 60s skew + replay window.
    Supports both 6-part (with X-Request-ID UUID nonce) and 5-part canonical strings.
    """
    if not x_service_id or not x_timestamp or not x_service_signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing internal HMAC authentication headers",
        )

    allowed_services = {
        s.strip() for s in settings.ALLOWED_INTERNAL_SERVICES.split(",") if s.strip()
    }
    service_id = x_service_id.strip()
    if service_id not in allowed_services:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown internal service identity",
        )

    try:
        req_ts = int(x_timestamp.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed X-Timestamp header",
        ) from exc

    normalized_req_id: Optional[str] = None
    if x_request_id is not None:
        raw_req_id = x_request_id.strip()
        try:
            uuid.UUID(raw_req_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Malformed X-Request-ID header",
            ) from exc
        normalized_req_id = raw_req_id

    now_ts = int(time.time())
    if abs(now_ts - req_ts) > settings.INTERNAL_SIGNATURE_MAX_SKEW_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Internal request signature expired or clock skew exceeded",
        )

    raw_body = await request.body()
    expected_sig = build_internal_signature(
        service_id=service_id,
        timestamp=req_ts,
        method=request.method,
        path=request.url.path,
        body=raw_body,
        secret=settings.INTERNAL_SERVICE_KEY,
        request_id=normalized_req_id,
    )
    sig_clean = x_service_signature.strip().lower()
    if not hmac.compare_digest(sig_clean, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal service signature",
        )

    # Single-use replay guard within 2x skew window
    replay_ttl = settings.INTERNAL_SIGNATURE_MAX_SKEW_SECONDS * 2
    try:
        redis_client = get_redis_client()
        if normalized_req_id is not None:
            req_claimed = await redis_client.set(
                f"internal:req:{service_id}:{normalized_req_id}",
                "1",
                nx=True,
                ex=replay_ttl,
            )
            if not req_claimed:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Replayed internal request ID rejected",
                )
        claimed = await redis_client.set(
            f"internal:sig:{service_id}:{sig_clean}",
            "1",
            nx=True,
            ex=replay_ttl,
        )
        if not claimed:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Replayed internal request signature rejected",
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal replay protection unavailable",
        ) from exc

    return service_id


@router.post(
    "/invoices/{invoice_id}/refund",
    response_model=RefundResponse,
    status_code=status.HTTP_200_OK,
)
async def internal_issue_refund(
    invoice_id: uuid.UUID,
    payload: InternalRefundRequest,
    _service_id: str = Depends(verify_internal_service_signature),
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
