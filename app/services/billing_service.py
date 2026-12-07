"""
Billing, Invoices & HITL Refund Service Layer.
Encapsulates tenant-isolated invoice queries, Redis/PostgreSQL idempotency checks,
cryptographic HMAC-SHA256 HITL approval signing/verification, and atomic refund execution.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.core.config import get_settings
from app.core.redis import get_redis_client
from app.models.audit import AuditLog
from app.models.billing import Invoice
from app.models.user import Customer
from app.schemas.billing import (
    ApproveRefundResponse,
    RefundRequest,
    RefundResponse,
)

settings = get_settings()
HITL_APPROVAL_THRESHOLD = Decimal("100.00")
HITL_APPROVAL_TTL_SECONDS = 900
IDEMPOTENCY_CACHE_TTL_SECONDS = 86400


class BillingNotFoundError(LookupError):
    """Raised when an invoice does not exist within the caller's tenant scope."""


class BillingForbiddenError(PermissionError):
    """Raised when HITL approval token verification fails or is replayed."""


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
) -> str:
    """Validate HITL approval token format, expiry, HMAC signature, and single-use consumption."""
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
        pass  # Non-blocking; fall through to durable DB idempotency check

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
    amount: Decimal,
) -> ApproveRefundResponse:
    """Issue a signed single-use 15-minute HMAC approval token for refunds > $100."""
    stmt = select(Invoice).where(Invoice.id == invoice_id, Invoice.org_id == org_id)
    invoice = (await db.execute(stmt)).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")

    remaining_balance = invoice.amount - invoice.refunded_amount
    if amount > remaining_balance:
        raise BillingBadRequestError(
            f"Approval amount {amount} exceeds remaining balance {remaining_balance}"
        )

    expires_at = int(time.time()) + HITL_APPROVAL_TTL_SECONDS
    signature = _sign_hitl_payload(
        invoice_id=invoice.id,
        amount=amount,
        org_id=org_id,
        approver_id=approver_id,
        expires_at=expires_at,
    )
    approval_token = f"{expires_at}.{approver_id}.{signature}"

    record_audit_log(
        db,
        org_id=org_id,
        actor_id=approver_id,
        action="refund.approve",
        resource_type="invoices",
        resource_id=invoice.id,
        details={
            "amount": str(amount),
            "expires_at": expires_at,
            "approval_signature": signature,
        },
    )
    await db.commit()

    return ApproveRefundResponse(
        invoice_id=invoice.id,
        amount=amount,
        approval_token=approval_token,
        expires_at=expires_at,
    )


async def issue_refund(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payload: RefundRequest,
) -> RefundResponse:
    """
    Execute a refund with idempotency, row locking (SELECT ... FOR UPDATE),
    balance checks, HITL HMAC verification (> $100), and atomic audit logging.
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
