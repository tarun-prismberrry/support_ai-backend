"""
Billing, Invoices & HITL Refund Service Layer.
Encapsulates tenant-isolated invoice queries, Redis/PostgreSQL idempotency checks,
cryptographic HMAC-SHA256 HITL approval signing/verification, separation of duties,
single-use Orchestrator resume dispatch, and atomic refund execution.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.core.config import get_settings
from app.core.redis import get_redis_client
from app.core.security import sign_internal_headers
from app.models.audit import AuditLog
from app.models.billing import Invoice
from app.models.user import Customer
from app.schemas.billing import (
    ApproveRefundRequest,
    ApproveRefundResponse,
    RefundRequest,
    RefundResponse,
    RejectRefundRequest,
    RejectRefundResponse,
)

settings = get_settings()
HITL_APPROVAL_THRESHOLD = Decimal("100.00")
HITL_APPROVAL_TTL_SECONDS = 900
IDEMPOTENCY_CACHE_TTL_SECONDS = 86400
HITL_DECISIONS_STREAM = "stream:hitl_decisions"
HITL_DECISION_LOCK_PREFIX = "hitl:decision:"


class BillingNotFoundError(LookupError):
    """Raised when an invoice does not exist within the caller's tenant scope."""


class BillingForbiddenError(PermissionError):
    """Raised when HITL approval token verification or separation of duties fails."""


class BillingConflictError(RuntimeError):
    """Raised when a single-use HITL decision is replayed for the same execution/job."""


class BillingBadRequestError(ValueError):
    """Raised on business-rule violations (balance check or missing HITL approval)."""

    def __init__(self, message: str, code: str = "BAD_REQUEST") -> None:
        super().__init__(message)
        self.code = code


def _is_billing_staff(permissions: list[str]) -> bool:
    """Return True when caller has org-wide billing or ticket permissions."""
    return bool(
        "*" in permissions
        or "ticket.read:org" in permissions
        or "refund.issue" in permissions
        or "refund.approve" in permissions
    )


async def _resolve_customer_id_for_user(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
) -> Optional[uuid.UUID]:
    """Resolve linked Customer profile UUID for an end-customer user."""
    stmt = select(Customer.id).where(
        Customer.user_id == user_id,
        Customer.org_id == org_id,
    )
    return (await db.execute(stmt)).scalar_one_or_none()


def _sign_hitl_payload(
    *,
    invoice_id: uuid.UUID,
    amount: Decimal,
    org_id: uuid.UUID,
    approver_id: uuid.UUID,
    expires_at: int,
) -> str:
    """Compute HMAC-SHA256 signature binding invoice, amount, org, approver, and expiry."""
    sign_payload = f"{invoice_id}:{amount}:{org_id}:{approver_id}:{expires_at}"
    return hmac.new(
        settings.JWT_SECRET_KEY.encode("utf-8"),
        sign_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


async def _verify_and_check_approval_token(
    db: AsyncSession,
    *,
    approval_token: str,
    invoice_id: uuid.UUID,
    amount: Decimal,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_is_super_admin: bool,
) -> str:
    """Validate HITL approval token format, expiry, HMAC, separation of duties, and single-use."""
    parts = approval_token.split(".")
    if len(parts) != 3:
        raise BillingForbiddenError("Invalid approval token format")

    token_expires_at_str, approver_id_str, signature = parts
    try:
        token_expires_at = int(token_expires_at_str)
        approver_uuid = uuid.UUID(approver_id_str)
    except ValueError as exc:
        raise BillingForbiddenError("Malformed parameters in approval token") from exc

    if int(time.time()) > token_expires_at:
        raise BillingForbiddenError("Approval token has expired")

    expected_sig = _sign_hitl_payload(
        invoice_id=invoice_id,
        amount=amount,
        org_id=org_id,
        approver_id=approver_uuid,
        expires_at=token_expires_at,
    )
    if not hmac.compare_digest(signature, expected_sig):
        raise BillingForbiddenError("Invalid or tampered approval token signature")

    if approver_uuid == actor_id and not actor_is_super_admin:
        raise BillingForbiddenError(
            "Separation of duties: refund executor cannot self-approve a high-risk refund"
        )

    consumed_stmt = select(AuditLog.id).where(
        AuditLog.org_id == org_id,
        AuditLog.action == "refund.issue",
        AuditLog.details["approval_signature"].astext == signature,
    )
    if (await db.execute(consumed_stmt)).scalar_one_or_none():
        raise BillingForbiddenError("Approval token has already been consumed")

    return signature


async def _find_idempotent_refund(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    idempotency_key: str,
    requested_amount: Decimal,
) -> Optional[RefundResponse]:
    """Check Redis fast-path and durable audit_logs for a prior execution of idempotency_key."""
    redis_key = f"idempotency:refund:{org_id}:{idempotency_key}"
    try:
        redis_client = get_redis_client()
        cached_bytes = await redis_client.get(redis_key)
        if cached_bytes:
            data = json.loads(cached_bytes.decode("utf-8") if isinstance(cached_bytes, bytes) else cached_bytes)
            return RefundResponse(
                invoice_id=uuid.UUID(data["invoice_id"]),
                amount=Decimal(data["amount"]),
                status=data["status"],
                refunded_amount=Decimal(data["refunded_amount"]),
                remaining_balance=Decimal(data["remaining_balance"]),
                idempotency_key=idempotency_key,
                audit_log_id=uuid.UUID(data["audit_log_id"]),
                message="Refund operation previously processed (idempotent replay from cache)",
            )
    except Exception:
        pass

    existing_stmt = select(AuditLog).where(
        AuditLog.org_id == org_id,
        AuditLog.action == "refund.issue",
        AuditLog.details["idempotency_key"].astext == idempotency_key,
    )
    existing_audit = (await db.execute(existing_stmt)).scalar_one_or_none()
    if not existing_audit:
        return None

    details = existing_audit.details or {}
    return RefundResponse(
        invoice_id=existing_audit.resource_id or invoice_id,
        amount=Decimal(details.get("amount", str(requested_amount))),
        status=details.get("new_status", "refunded"),
        refunded_amount=Decimal(details.get("new_refunded_amount", "0.00")),
        remaining_balance=Decimal(details.get("remaining_balance", "0.00")),
        idempotency_key=idempotency_key,
        audit_log_id=existing_audit.id,
        message="Refund operation previously processed (idempotent replay)",
    )


async def _ensure_single_use_hitl_decision(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    decision_id: uuid.UUID,
    job_id: Optional[uuid.UUID],
    execution_id: Optional[uuid.UUID],
) -> None:
    """Ensure a paused job_id or execution_id receives at most one HITL decision."""
    filters = []
    if execution_id is not None:
        filters.append(AuditLog.details["execution_id"].astext == str(execution_id))
    if job_id is not None:
        filters.append(AuditLog.details["job_id"].astext == str(job_id))
    if not filters:
        return

    existing_stmt = select(AuditLog.id).where(
        AuditLog.org_id == org_id,
        AuditLog.action.in_(["refund.approve", "refund.reject"]),
        or_(*filters),
    )
    if (await db.execute(existing_stmt)).scalar_one_or_none():
        raise BillingConflictError("HITL decision already recorded for this paused execution")

    scope_id = execution_id or job_id
    try:
        redis_client = get_redis_client()
        claimed = await redis_client.set(
            f"{HITL_DECISION_LOCK_PREFIX}{org_id}:{scope_id}",
            str(decision_id),
            nx=True,
            ex=IDEMPOTENCY_CACHE_TTL_SECONDS,
        )
        if not claimed:
            raise BillingConflictError("HITL decision already recorded for this paused execution")
    except BillingConflictError:
        raise
    except Exception:
        pass


async def _dispatch_hitl_decision(payload: dict[str, Any]) -> bool:
    """
    Deliver a committed HITL decision to the Orchestrator via Redis Stream
    (`stream:hitl_decisions`) and optional authenticated HTTP callback.
    """
    dispatched = False
    try:
        redis_client = get_redis_client()
        await redis_client.xadd(
            HITL_DECISIONS_STREAM,
            {"payload": json.dumps(payload)},
            maxlen=10000,
            approximate=True,
        )
        dispatched = True
    except Exception:
        pass

    if settings.ORCHESTRATOR_INTERNAL_URL:
        callback_path = "/internal/hitl/decision"
        callback_url = f"{settings.ORCHESTRATOR_INTERNAL_URL.rstrip('/')}{callback_path}"
        raw_body = json.dumps(payload).encode("utf-8")
        signed_headers = {
            "Content-Type": "application/json",
            **sign_internal_headers(
                service_id="agentic-backend",
                method="POST",
                path=callback_path,
                body=raw_body,
            ),
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    callback_url,
                    content=raw_body,
                    headers=signed_headers,
                )
                if resp.status_code < 300:
                    dispatched = True
        except Exception:
            pass

    return dispatched


async def list_invoices(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    permissions: list[str],
    customer_id: Optional[uuid.UUID] = None,
    limit: int = 10,
    offset: int = 0,
) -> list[Invoice]:
    """List invoices scoped to org_id (and linked customer for non-staff callers)."""
    stmt = select(Invoice).where(Invoice.org_id == org_id)

    if _is_billing_staff(permissions):
        if customer_id:
            stmt = stmt.where(Invoice.customer_id == customer_id)
    else:
        resolved_customer_id = await _resolve_customer_id_for_user(db, user_id=user_id, org_id=org_id)
        if not resolved_customer_id:
            return []
        stmt = stmt.where(Invoice.customer_id == resolved_customer_id)

    stmt = stmt.order_by(Invoice.created_at.desc()).limit(limit).offset(offset)
    return list((await db.execute(stmt)).scalars().all())


async def get_invoice_details(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    permissions: list[str],
    invoice_id: uuid.UUID,
) -> Invoice:
    """Retrieve a single invoice, enforcing org_id and customer ownership boundaries."""
    stmt = select(Invoice).where(
        Invoice.id == invoice_id,
        Invoice.org_id == org_id,
    )
    if not _is_billing_staff(permissions):
        resolved_customer_id = await _resolve_customer_id_for_user(db, user_id=user_id, org_id=org_id)
        if not resolved_customer_id:
            raise BillingNotFoundError("Invoice not found")
        stmt = stmt.where(Invoice.customer_id == resolved_customer_id)

    invoice = (await db.execute(stmt)).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")
    return invoice


async def approve_refund(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    approver_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payload: ApproveRefundRequest,
) -> ApproveRefundResponse:
    """
    Issue a signed single-use 15-minute HMAC approval token for refunds > $100,
    enforce separation of duties, and dispatch resume decision if Orchestrator IDs are attached.
    """
    if payload.requested_by is not None and payload.requested_by == approver_id:
        raise BillingForbiddenError(
            "Separation of duties: approver cannot approve their own refund request"
        )

    stmt = select(Invoice).where(Invoice.id == invoice_id, Invoice.org_id == org_id)
    invoice = (await db.execute(stmt)).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")

    remaining_balance = invoice.amount - invoice.refunded_amount
    if payload.amount > remaining_balance:
        raise BillingBadRequestError(
            f"Approval amount {payload.amount} exceeds remaining balance {remaining_balance}"
        )

    has_orchestrator_ctx = any(
        v is not None for v in (payload.job_id, payload.execution_id, payload.thread_id)
    )
    decision_id = uuid.uuid4() if has_orchestrator_ctx else None

    if decision_id is not None:
        await _ensure_single_use_hitl_decision(
            db,
            org_id=org_id,
            decision_id=decision_id,
            job_id=payload.job_id,
            execution_id=payload.execution_id,
        )

    expires_at = int(time.time()) + HITL_APPROVAL_TTL_SECONDS
    signature = _sign_hitl_payload(
        invoice_id=invoice.id,
        amount=payload.amount,
        org_id=org_id,
        approver_id=approver_id,
        expires_at=expires_at,
    )
    approval_token = f"{expires_at}.{approver_id}.{signature}"

    audit_details: dict[str, Any] = {
        "amount": str(payload.amount),
        "expires_at": expires_at,
        "approval_signature": signature,
    }
    if payload.requested_by:
        audit_details["requested_by"] = str(payload.requested_by)
    if decision_id:
        audit_details["decision_id"] = str(decision_id)
    if payload.job_id:
        audit_details["job_id"] = str(payload.job_id)
    if payload.execution_id:
        audit_details["execution_id"] = str(payload.execution_id)
    if payload.thread_id:
        audit_details["thread_id"] = str(payload.thread_id)
    if payload.mode:
        audit_details["mode"] = payload.mode

    record_audit_log(
        db,
        org_id=org_id,
        actor_id=approver_id,
        action="refund.approve",
        resource_type="invoices",
        resource_id=invoice.id,
        details=audit_details,
    )
    # Persist Backend approval BEFORE dispatching resume to Orchestrator
    await db.commit()

    resume_dispatched = False
    if decision_id is not None:
        resume_dispatched = await _dispatch_hitl_decision(
            {
                "decision_id": str(decision_id),
                "decision": "approved",
                "invoice_id": str(invoice.id),
                "amount": str(payload.amount),
                "org_id": str(org_id),
                "approver_id": str(approver_id),
                "approval_token": approval_token,
                "reason": payload.reason,
                "idempotency_key": payload.idempotency_key,
                "job_id": str(payload.job_id) if payload.job_id else None,
                "execution_id": str(payload.execution_id) if payload.execution_id else None,
                "thread_id": str(payload.thread_id) if payload.thread_id else None,
                "mode": payload.mode,
                "decided_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    return ApproveRefundResponse(
        invoice_id=invoice.id,
        amount=payload.amount,
        approval_token=approval_token,
        expires_at=expires_at,
        decision_id=decision_id,
        resume_dispatched=resume_dispatched,
    )


async def reject_refund(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    approver_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payload: RejectRefundRequest,
) -> RejectRefundResponse:
    """
    Record an explicit HITL refund rejection without mutating the invoice,
    and dispatch single-use rejection decision to Orchestrator.
    """
    if payload.requested_by is not None and payload.requested_by == approver_id:
        raise BillingForbiddenError(
            "Separation of duties: approver cannot decide their own refund request"
        )

    stmt = select(Invoice).where(Invoice.id == invoice_id, Invoice.org_id == org_id)
    invoice = (await db.execute(stmt)).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")

    decision_id = uuid.uuid4()
    await _ensure_single_use_hitl_decision(
        db,
        org_id=org_id,
        decision_id=decision_id,
        job_id=payload.job_id,
        execution_id=payload.execution_id,
    )

    audit_entry = record_audit_log(
        db,
        org_id=org_id,
        actor_id=approver_id,
        action="refund.reject",
        resource_type="invoices",
        resource_id=invoice.id,
        details={
            "decision_id": str(decision_id),
            "amount": str(payload.amount),
            "reason": payload.reason,
            "requested_by": str(payload.requested_by) if payload.requested_by else None,
            "job_id": str(payload.job_id) if payload.job_id else None,
            "execution_id": str(payload.execution_id) if payload.execution_id else None,
            "thread_id": str(payload.thread_id) if payload.thread_id else None,
            "mode": payload.mode,
        },
    )
    await db.commit()

    has_orchestrator_ctx = any(
        v is not None for v in (payload.job_id, payload.execution_id, payload.thread_id)
    )
    resume_dispatched = False
    if has_orchestrator_ctx:
        resume_dispatched = await _dispatch_hitl_decision(
            {
                "decision_id": str(decision_id),
                "decision": "rejected",
                "invoice_id": str(invoice.id),
                "amount": str(payload.amount),
                "org_id": str(org_id),
                "approver_id": str(approver_id),
                "approval_token": None,
                "reason": payload.reason,
                "job_id": str(payload.job_id) if payload.job_id else None,
                "execution_id": str(payload.execution_id) if payload.execution_id else None,
                "thread_id": str(payload.thread_id) if payload.thread_id else None,
                "mode": payload.mode,
                "decided_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    return RejectRefundResponse(
        invoice_id=invoice.id,
        decision_id=decision_id,
        status="rejected",
        resume_dispatched=resume_dispatched,
        audit_log_id=audit_entry.id,
    )


async def issue_refund(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payload: RefundRequest,
    actor_is_super_admin: bool = False,
) -> RefundResponse:
    """
    Execute a refund with idempotency, row locking (SELECT ... FOR UPDATE),
    balance checks, HITL HMAC verification (> $100), separation of duties, and audit logging.
    """
    replayed = await _find_idempotent_refund(
        db,
        org_id=org_id,
        invoice_id=invoice_id,
        idempotency_key=payload.idempotency_key,
        requested_amount=payload.amount,
    )
    if replayed is not None:
        return replayed

    stmt = (
        select(Invoice)
        .where(Invoice.id == invoice_id, Invoice.org_id == org_id)
        .with_for_update()
    )
    invoice = (await db.execute(stmt)).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")

    remaining_balance = invoice.amount - invoice.refunded_amount
    if payload.amount <= Decimal("0.00"):
        raise BillingBadRequestError("Refund amount must be strictly greater than zero")
    if payload.amount > remaining_balance:
        raise BillingBadRequestError(
            f"Refund amount {payload.amount} exceeds remaining unrefunded balance {remaining_balance}"
        )

    approval_signature: Optional[str] = None
    if payload.amount > HITL_APPROVAL_THRESHOLD:
        if not payload.approval_token:
            raise BillingBadRequestError(
                f"Refund amount ${payload.amount} exceeds threshold $100.00 and requires an admin approval token",
                code="REQUIRES_APPROVAL",
            )
        approval_signature = await _verify_and_check_approval_token(
            db,
            approval_token=payload.approval_token,
            invoice_id=invoice.id,
            amount=payload.amount,
            org_id=org_id,
            actor_id=actor_id,
            actor_is_super_admin=actor_is_super_admin,
        )

    invoice.refunded_amount += payload.amount
    new_remaining = invoice.amount - invoice.refunded_amount
    invoice.status = "refunded" if invoice.refunded_amount >= invoice.amount else "partially_refunded"

    audit_entry = record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action="refund.issue",
        resource_type="invoices",
        resource_id=invoice.id,
        details={
            "amount": str(payload.amount),
            "reason": payload.reason,
            "idempotency_key": payload.idempotency_key,
            "approval_signature": approval_signature,
            "new_refunded_amount": str(invoice.refunded_amount),
            "new_status": invoice.status,
            "remaining_balance": str(new_remaining),
        },
    )
    await db.commit()
    await db.refresh(invoice)

    redis_key = f"idempotency:refund:{org_id}:{payload.idempotency_key}"
    try:
        redis_client = get_redis_client()
        await redis_client.set(
            redis_key,
            json.dumps({
                "invoice_id": str(invoice.id),
                "amount": str(payload.amount),
                "status": invoice.status,
                "refunded_amount": str(invoice.refunded_amount),
                "remaining_balance": str(new_remaining),
                "idempotency_key": payload.idempotency_key,
                "audit_log_id": str(audit_entry.id),
            }),
            ex=IDEMPOTENCY_CACHE_TTL_SECONDS,
        )
    except Exception:
        pass

    return RefundResponse(
        invoice_id=invoice.id,
        amount=payload.amount,
        status=invoice.status,
        refunded_amount=invoice.refunded_amount,
        remaining_balance=new_remaining,
        idempotency_key=payload.idempotency_key,
        audit_log_id=audit_entry.id,
        message="Refund executed successfully",
    )
