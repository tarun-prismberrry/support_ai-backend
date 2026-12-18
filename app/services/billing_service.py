"""
Billing, Invoices & HITL Refund Service Layer.
Encapsulates tenant-isolated invoice queries, advisory-locked Redis/PostgreSQL
idempotency checks with canonical request-hash verification, cryptographic HMAC-SHA256
HITL approval signing/verification, separation of duties, fail-closed single-use
Orchestrator resume dispatch, and atomic refund execution.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import struct
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

import httpx
from sqlalchemy import and_, false, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_log
from app.core.config import get_settings
from app.core.pagination import (
    SortColumnSpec,
    canonicalize_filters,
    compute_scope_hash,
    paginate_keyset_query,
    resolve_page_size,
    validate_sort_order,
)
from app.core.redis import get_redis_client
from app.core.security import sign_internal_headers
from app.models.audit import AuditLog
from app.models.billing import Invoice
from app.models.user import Customer
from app.schemas.billing import (
    ApproveRefundRequest,
    ApproveRefundResponse,
    InvoiceResponse,
    PaymentCallbackRequest,
    ReconcileRefundRequest,
    RefundHistoryItemResponse,
    RefundRequest,
    RefundResponse,
    RejectRefundRequest,
    RejectRefundResponse,
)
from app.schemas.pagination import PaginatedResponse
from app.services.payment_provider import (
    PaymentDeclinedError,
    PaymentOutcome,
    PaymentTimeoutError,
    get_payment_provider,
)

logger = logging.getLogger(__name__)
settings = get_settings()
HITL_APPROVAL_THRESHOLD = Decimal("100.00")
HITL_APPROVAL_THRESHOLD_CENTS = 10_000
HITL_APPROVAL_TTL_SECONDS = 900
IDEMPOTENCY_CACHE_TTL_SECONDS = 86400
HITL_DECISIONS_STREAM = "stream:hitl_decisions"
HITL_DECISION_LOCK_PREFIX = "hitl:decision:"


def _to_minor_units(amount: Decimal) -> int:
    """Convert a positive/non-negative monetary Decimal to exact integer minor units (cents)."""
    try:
        quantized = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return int((quantized * 100).to_integral_exact())
    except (InvalidOperation, ValueError) as exc:
        raise BillingBadRequestError("Invalid monetary amount precision") from exc


class BillingNotFoundError(LookupError):
    """Raised when an invoice does not exist within the caller's tenant scope."""


class BillingForbiddenError(PermissionError):
    """Raised when HITL approval token verification or separation of duties fails."""

    def __init__(self, message: str, code: str = "FORBIDDEN") -> None:
        super().__init__(message)
        self.code = code


class BillingConflictError(RuntimeError):
    """Raised on conflicting idempotency reuse or duplicate HITL decision."""


class BillingUnavailableError(RuntimeError):
    """Raised when required Redis coordination fails closed."""


class BillingUnknownStateError(RuntimeError):
    """Raised when payment provider timed out after receiving request and needs reconciliation."""

    def __init__(self, message: str, code: str = "UNKNOWN_EXECUTION_STATE") -> None:
        super().__init__(message)
        self.code = code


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


def _get_invoice_currency(invoice: Any) -> str:
    """Resolve normalized uppercase invoice currency, defaulting to USD for sparse unit stubs."""
    raw = getattr(invoice, "currency", None)
    return str(raw).strip().upper() if raw else "USD"


def _sign_hitl_payload(
    *,
    operation: str = "refund.approve",
    invoice_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    org_id: uuid.UUID,
    approver_id: uuid.UUID,
    expires_at: int,
    nonce: str,
) -> str:
    """Compute HMAC-SHA256 binding operation, invoice, amount, currency, org, approver, expiry, and nonce."""
    normalized_amount = Decimal(amount).quantize(Decimal("0.01"))
    normalized_currency = currency.strip().upper()
    sign_payload = (
        f"{operation}:{invoice_id}:{normalized_amount:.2f}:{normalized_currency}:"
        f"{org_id}:{approver_id}:{expires_at}:{nonce}"
    )
    return hmac.new(
        settings.JWT_SECRET_KEY.encode("utf-8"),
        sign_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _compute_refund_request_hash(
    *,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    actor_id: uuid.UUID,
) -> str:
    """Compute canonical SHA-256 fingerprint binding an idempotency_key to exact refund parameters."""
    normalized_amount = Decimal(amount).quantize(Decimal("0.01"))
    canonical = f"{org_id}:{invoice_id}:{normalized_amount:.2f}:{currency.strip().upper()}:{actor_id}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _advisory_lock_keys(namespace: str, scope: str) -> tuple[int, int]:
    """Derive deterministic signed 32-bit integer pair for pg_advisory_xact_lock."""
    digest = hashlib.sha256(f"{namespace}:{scope}".encode("utf-8")).digest()
    return struct.unpack(">ii", digest[:8])


async def _verify_and_check_approval_token(
    db: AsyncSession,
    *,
    approval_token: str,
    invoice_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_is_super_admin: bool,
) -> tuple[str, str]:
    """Validate HITL approval token format, expiry, HMAC, currency, separation of duties, and atomic single-use."""
    parts = approval_token.split(".")
    if len(parts) != 4:
        raise BillingForbiddenError("Invalid approval token format")

    token_expires_at_str, approver_id_str, nonce, signature = parts
    if not nonce or len(nonce) < 8:
        raise BillingForbiddenError("Malformed nonce in approval token")
    try:
        token_expires_at = int(token_expires_at_str)
        approver_uuid = uuid.UUID(approver_id_str)
    except ValueError as exc:
        raise BillingForbiddenError("Malformed parameters in approval token") from exc

    if int(time.time()) > token_expires_at:
        raise BillingForbiddenError("Approval token has expired", code="APPROVAL_EXPIRED")

    expected_sig = _sign_hitl_payload(
        operation="refund.approve",
        invoice_id=invoice_id,
        amount=amount,
        currency=currency,
        org_id=org_id,
        approver_id=approver_uuid,
        expires_at=token_expires_at,
        nonce=nonce,
    )
    if not hmac.compare_digest(signature, expected_sig):
        raise BillingForbiddenError("Invalid or tampered approval token signature")

    if approver_uuid == actor_id and not actor_is_super_admin:
        raise BillingForbiddenError(
            "Separation of duties: refund executor cannot self-approve a high-risk refund"
        )

    # Acquire transaction-scoped advisory lock on the single-use nonce before checking consumption.
    nk1, nk2 = _advisory_lock_keys("hitl_nonce", f"{org_id}:{nonce}")
    await db.execute(text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": nk1, "k2": nk2})

    consumed_stmt = select(AuditLog.id).where(
        AuditLog.org_id == org_id,
        AuditLog.action.in_(("refund.issue", "refund.unknown_state")),
        or_(
            AuditLog.details["approval_nonce"].astext == nonce,
            AuditLog.details["approval_signature"].astext == signature,
        ),
    )
    if (await db.execute(consumed_stmt)).scalar_one_or_none():
        raise BillingForbiddenError("Approval token has already been consumed")

    return signature, nonce


def _validate_idempotent_fingerprint(
    *,
    stored_hash: Optional[str],
    expected_hash: str,
    stored_invoice_id: uuid.UUID,
    expected_invoice_id: uuid.UUID,
    stored_amount: Decimal,
    expected_amount: Decimal,
) -> None:
    """Reject reuse of an existing idempotency_key with mismatched refund parameters."""
    if stored_hash:
        if not hmac.compare_digest(stored_hash, expected_hash):
            raise BillingConflictError(
                "Idempotency key has already been used for a different refund request"
            )
        return
    if stored_invoice_id != expected_invoice_id or stored_amount != expected_amount:
        raise BillingConflictError(
            "Idempotency key has already been used for a different refund request"
        )


async def _find_redis_idempotent_refund(
    *,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    idempotency_key: str,
    requested_amount: Decimal,
    request_hash: str,
) -> Optional[RefundResponse]:
    """Check Redis fast-path cache for an existing execution of idempotency_key."""
    redis_key = f"idempotency:refund:{org_id}:{idempotency_key}"
    try:
        redis_client = get_redis_client()
        cached_bytes = await redis_client.get(redis_key)
    except Exception:
        return None

    if not cached_bytes:
        return None

    data = json.loads(cached_bytes.decode("utf-8") if isinstance(cached_bytes, bytes) else cached_bytes)
    cached_invoice_id = uuid.UUID(data["invoice_id"])
    cached_amount = Decimal(data["amount"])
    _validate_idempotent_fingerprint(
        stored_hash=data.get("request_hash"),
        expected_hash=request_hash,
        stored_invoice_id=cached_invoice_id,
        expected_invoice_id=invoice_id,
        stored_amount=cached_amount,
        expected_amount=requested_amount,
    )
    return RefundResponse(
        invoice_id=cached_invoice_id,
        amount=cached_amount,
        status=data["status"],
        refunded_amount=Decimal(data["refunded_amount"]),
        remaining_balance=Decimal(data["remaining_balance"]),
        idempotency_key=idempotency_key,
        audit_log_id=uuid.UUID(data["audit_log_id"]),
        message="Refund operation previously processed (idempotent replay from cache)",
    )


async def _find_db_idempotent_refund(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    idempotency_key: str,
    requested_amount: Decimal,
    request_hash: str,
) -> Optional[RefundResponse]:
    """Check durable audit_logs table under lock for a prior execution of idempotency_key."""
    existing_stmt = select(AuditLog).where(
        AuditLog.org_id == org_id,
        AuditLog.action == "refund.issue",
        AuditLog.details["idempotency_key"].astext == idempotency_key,
    )
    existing_audit = (await db.execute(existing_stmt)).scalar_one_or_none()
    if not existing_audit:
        return None

    details = existing_audit.details or {}
    stored_invoice_id = existing_audit.resource_id or invoice_id
    stored_amount = Decimal(details.get("amount", str(requested_amount)))
    _validate_idempotent_fingerprint(
        stored_hash=details.get("request_hash"),
        expected_hash=request_hash,
        stored_invoice_id=stored_invoice_id,
        expected_invoice_id=invoice_id,
        stored_amount=stored_amount,
        expected_amount=requested_amount,
    )
    return RefundResponse(
        invoice_id=stored_invoice_id,
        amount=stored_amount,
        status=details.get("new_status", "refunded"),
        refunded_amount=Decimal(details.get("new_refunded_amount", "0.00")),
        remaining_balance=Decimal(details.get("remaining_balance", "0.00")),
        idempotency_key=idempotency_key,
        audit_log_id=existing_audit.id,
        message="Refund operation previously processed (idempotent replay)",
    )


async def _validate_hitl_correlation_before_commit(
    *,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    amount: Decimal,
    decision: str,
    job_id: Optional[uuid.UUID],
    execution_id: Optional[uuid.UUID],
    thread_id: Optional[uuid.UUID],
    mode: Optional[str],
) -> None:
    """
    Validate HITL decision correlation BEFORE acquiring single-use locks or committing audit logs.
    Prevents mismatched invoice/execution/org/amount requests from permanently consuming an
    execution's approval opportunity.
    """
    if job_id is not None:
        try:
            redis_client = get_redis_client()
            raw_ctx = await redis_client.get(f"hitl:job_ctx:{job_id}")
        except Exception as exc:
            raise BillingUnavailableError("HITL decision coordination store unavailable") from exc

        if raw_ctx is not None:
            raw_text = raw_ctx.decode("utf-8") if isinstance(raw_ctx, bytes) else raw_ctx
            try:
                job_ctx = json.loads(raw_text)
            except (TypeError, json.JSONDecodeError) as exc:
                raise BillingConflictError("Corrupted HITL job correlation metadata") from exc

            if not isinstance(job_ctx, dict):
                raise BillingConflictError("Invalid HITL job correlation metadata")

            if job_ctx.get("org_id") != str(org_id):
                raise BillingConflictError("HITL decision does not match paused execution context")
            if execution_id is not None and job_ctx.get("execution_id") != str(execution_id):
                raise BillingConflictError("HITL decision does not match paused execution context")
            if thread_id is not None and job_ctx.get("thread_id") != str(thread_id):
                raise BillingConflictError("HITL decision does not match paused execution context")
            stored_invoice = job_ctx.get("invoice_id")
            if stored_invoice and stored_invoice != str(invoice_id):
                raise BillingConflictError("HITL decision does not match paused execution context")
            raw_amount = job_ctx.get("amount")
            try:
                stored_amount = Decimal(str(raw_amount).strip())
            except Exception as exc:
                raise BillingConflictError("Malformed stored amount in HITL job correlation") from exc
            if not stored_amount.is_finite() or stored_amount != amount:
                raise BillingConflictError("HITL decision does not match paused execution context")
            stored_mode = job_ctx.get("mode")
            if mode is not None and stored_mode is not None and stored_mode != mode:
                raise BillingConflictError("HITL decision does not match paused execution context")

    if settings.ORCHESTRATOR_INTERNAL_URL and (job_id is not None or execution_id is not None):
        validate_path = "/internal/hitl/validate"
        validate_url = f"{settings.ORCHESTRATOR_INTERNAL_URL.rstrip('/')}{validate_path}"
        body_payload = {
            "decision": decision,
            "invoice_id": str(invoice_id),
            "amount": str(amount),
            "org_id": str(org_id),
            "job_id": str(job_id) if job_id else None,
            "execution_id": str(execution_id) if execution_id else None,
            "thread_id": str(thread_id) if thread_id else None,
            "mode": mode,
        }
        raw_body = json.dumps(body_payload).encode("utf-8")
        signed_headers = {
            "Content-Type": "application/json",
            **sign_internal_headers(
                service_id="agentic-backend",
                method="POST",
                path=validate_path,
                body=raw_body,
            ),
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    validate_url,
                    content=raw_body,
                    headers=signed_headers,
                )
        except Exception as exc:
            raise BillingUnavailableError(
                "Orchestrator HITL validation service unavailable"
            ) from exc

        if resp.status_code in (404, 409, 422):
            raise BillingConflictError("HITL decision does not match paused execution context")
        if resp.status_code >= 500:
            raise BillingUnavailableError("Orchestrator HITL validation service unavailable")


async def _release_hitl_decision_lock(lock_key: Optional[str]) -> None:
    """Best-effort cleanup of a claimed Redis HITL single-use lock after failed commit/dispatch."""
    if not lock_key:
        return
    try:
        redis_client = get_redis_client()
        await redis_client.delete(lock_key)
    except Exception:
        pass


async def _ensure_single_use_hitl_decision(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    decision_id: uuid.UUID,
    job_id: Optional[uuid.UUID],
    execution_id: Optional[uuid.UUID],
    thread_id: Optional[uuid.UUID],
) -> Optional[str]:
    """
    Fail-closed single-use enforcement for paused Orchestrator HITL decisions.
    Supports execution_id, job_id, and thread_id-only requests and serializes
    concurrent callers with pg_advisory_xact_lock + Redis SET NX.
    """
    filters = []
    if execution_id is not None:
        filters.append(AuditLog.details["execution_id"].astext == str(execution_id))
    if job_id is not None:
        filters.append(AuditLog.details["job_id"].astext == str(job_id))
    if execution_id is None and job_id is None and thread_id is not None:
        filters.append(
            and_(
                AuditLog.resource_id == invoice_id,
                AuditLog.details["thread_id"].astext == str(thread_id),
            )
        )
    if not filters:
        return None

    scope_key = str(execution_id or job_id or f"{invoice_id}:{thread_id}")
    k1, k2 = _advisory_lock_keys("hitl", f"{org_id}:{scope_key}")
    await db.execute(text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": k1, "k2": k2})

    existing_stmt = select(AuditLog.id).where(
        AuditLog.org_id == org_id,
        AuditLog.action.in_(["refund.approve", "refund.reject"]),
        or_(*filters),
    )
    if (await db.execute(existing_stmt)).scalar_one_or_none():
        raise BillingConflictError("HITL decision already recorded for this paused execution")

    lock_key = f"{HITL_DECISION_LOCK_PREFIX}{org_id}:{scope_key}"
    try:
        redis_client = get_redis_client()
        claimed = await redis_client.set(
            lock_key,
            str(decision_id),
            nx=True,
            ex=IDEMPOTENCY_CACHE_TTL_SECONDS,
        )
    except Exception as exc:
        raise BillingUnavailableError("HITL decision coordination store unavailable") from exc

    if not claimed:
        raise BillingConflictError("HITL decision already recorded for this paused execution")
    return lock_key


async def _dispatch_hitl_decision(payload: dict[str, Any]) -> bool:
    """
    Deliver a committed HITL decision to the Orchestrator via Redis Stream
    (`stream:hitl_decisions`) and optional HMAC-signed HTTP callback.
    """
    dispatched = False
    meta = {
        "decision_id": payload.get("decision_id"),
        "execution_id": payload.get("execution_id"),
        "job_id": payload.get("job_id"),
        "thread_id": payload.get("thread_id"),
    }
    try:
        redis_client = get_redis_client()
        await redis_client.xadd(
            HITL_DECISIONS_STREAM,
            {"payload": json.dumps(payload)},
            maxlen=10000,
            approximate=True,
        )
        dispatched = True
    except Exception as exc:
        logger.warning(
            "HITL stream dispatch failed (%s): decision=%s execution=%s job=%s thread=%s",
            type(exc).__name__,
            meta["decision_id"],
            meta["execution_id"],
            meta["job_id"],
            meta["thread_id"],
        )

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
                else:
                    logger.warning(
                        "HITL HTTP webhook returned status=%s decision=%s execution=%s",
                        resp.status_code,
                        meta["decision_id"],
                        meta["execution_id"],
                    )
        except Exception as exc:
            logger.warning(
                "HITL HTTP webhook failed (%s): decision=%s execution=%s job=%s",
                type(exc).__name__,
                meta["decision_id"],
                meta["execution_id"],
                meta["job_id"],
            )

    return dispatched


INVOICE_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "created_at_desc": [
        SortColumnSpec(Invoice.created_at, descending=True, kind="datetime"),
        SortColumnSpec(Invoice.id, descending=True, kind="uuid"),
    ],
    "created_at_asc": [
        SortColumnSpec(Invoice.created_at, descending=False, kind="datetime"),
        SortColumnSpec(Invoice.id, descending=False, kind="uuid"),
    ],
    "amount_desc": [
        SortColumnSpec(Invoice.amount, descending=True, kind="decimal"),
        SortColumnSpec(Invoice.id, descending=True, kind="uuid"),
    ],
    "amount_asc": [
        SortColumnSpec(Invoice.amount, descending=False, kind="decimal"),
        SortColumnSpec(Invoice.id, descending=False, kind="uuid"),
    ],
}

REFUND_HISTORY_SORT_SPECS: dict[str, list[SortColumnSpec]] = {
    "created_at_desc": [
        SortColumnSpec(AuditLog.created_at, descending=True, kind="datetime"),
        SortColumnSpec(AuditLog.id, descending=True, kind="uuid"),
    ],
    "created_at_asc": [
        SortColumnSpec(AuditLog.created_at, descending=False, kind="datetime"),
        SortColumnSpec(AuditLog.id, descending=False, kind="uuid"),
    ],
}

_BILLING_SCOPE_PERMS = {
    "*",
    "ticket.read:org",
    "refund.issue",
    "refund.approve",
    "billing.read:org",
    "billing.read:own",
}


async def list_invoices(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    permissions: list[str],
    customer_id: Optional[uuid.UUID] = None,
    status_filter: Optional[str] = None,
    ticket_id: Optional[uuid.UUID] = None,
    query: Optional[str] = None,
    sort_order: str = "created_at_desc",
    cursor: Optional[str] = None,
    page_size: Optional[int] = None,
    limit: Optional[int] = None,
    include_total: bool = True,
) -> PaginatedResponse[InvoiceResponse]:
    """List invoices with cursor-based keyset pagination scoped to org_id & billing RBAC."""
    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, INVOICE_SORT_SPECS)
    sort_specs = INVOICE_SORT_SPECS[validated_sort]

    stmt = select(Invoice).where(Invoice.org_id == org_id)
    is_staff = _is_billing_staff(permissions)
    resolved_customer_id: Optional[uuid.UUID] = None

    if is_staff:
        if customer_id is not None:
            stmt = stmt.where(Invoice.customer_id == customer_id)
    else:
        resolved_customer_id = await _resolve_customer_id_for_user(db, user_id=user_id, org_id=org_id)
        if customer_id is not None and (not resolved_customer_id or customer_id != resolved_customer_id):
            raise BillingForbiddenError("Customers cannot query invoices of another customer")
        if not resolved_customer_id:
            stmt = stmt.where(false())
        else:
            stmt = stmt.where(Invoice.customer_id == resolved_customer_id)

    if status_filter and status_filter.strip():
        stmt = stmt.where(Invoice.status == status_filter.strip().lower())
    if ticket_id is not None:
        stmt = stmt.where(Invoice.ticket_id == ticket_id)
    if query and query.strip():
        pattern = f"%{query.strip()}%"
        stmt = stmt.where(Invoice.product_name.ilike(pattern))

    applied_filters = canonicalize_filters(
        {
            "customer_id": customer_id if is_staff else None,
            "status": status_filter.strip().lower() if status_filter and status_filter.strip() else None,
            "ticket_id": ticket_id,
            "query": query,
        }
    )
    scope_hash = compute_scope_hash(
        org_id=org_id,
        user_id=user_id,
        customer_id=resolved_customer_id,
        permissions=[p for p in permissions if p in _BILLING_SCOPE_PERMS],
    )
    sort_attr = "amount" if validated_sort.startswith("amount") else "created_at"
    return await paginate_keyset_query(
        db=db,
        base_stmt=stmt,
        resource="invoices",
        org_id=org_id,
        user_id=user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters=applied_filters,
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        key_extractor=lambda row: [getattr(row, sort_attr), row.id],
        item_serializer=lambda row: InvoiceResponse.model_validate(row),
    )


def _serialize_refund_history_row(row: Any) -> RefundHistoryItemResponse:
    audit, invoice = row[0], row[1]
    details = audit.details if isinstance(audit.details, dict) else {}
    raw_amount = details.get("amount")
    parsed_amount: Optional[Decimal] = None
    if raw_amount is not None:
        try:
            parsed_amount = Decimal(str(raw_amount))
        except (InvalidOperation, ValueError):
            parsed_amount = None
    return RefundHistoryItemResponse(
        id=audit.id,
        org_id=audit.org_id,
        invoice_id=audit.resource_id or (invoice.id if invoice else None),
        customer_id=invoice.customer_id if invoice else None,
        actor_id=audit.actor_id,
        action=audit.action,
        amount=parsed_amount,
        currency=str(details.get("currency") or (invoice.currency if invoice else "USD") or "USD").upper(),
        reason=details.get("reason"),
        invoice_status=invoice.status if invoice else None,
        product_name=invoice.product_name if invoice else None,
        idempotency_key=details.get("idempotency_key"),
        created_at=audit.created_at,
    )


async def list_refund_history(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    permissions: list[str],
    customer_id: Optional[uuid.UUID] = None,
    invoice_id: Optional[uuid.UUID] = None,
    action: Optional[str] = None,
    sort_order: str = "created_at_desc",
    cursor: Optional[str] = None,
    page_size: Optional[int] = None,
    limit: Optional[int] = None,
    include_total: bool = True,
) -> PaginatedResponse[RefundHistoryItemResponse]:
    """List paginated refund audit history enforcing tenant and customer ownership boundaries."""
    effective_page_size = resolve_page_size(page_size, limit=limit)
    validated_sort = validate_sort_order(sort_order, REFUND_HISTORY_SORT_SPECS)
    sort_specs = REFUND_HISTORY_SORT_SPECS[validated_sort]

    is_staff = _is_billing_staff(permissions)
    resolved_customer_id: Optional[uuid.UUID] = None

    stmt = (
        select(AuditLog, Invoice)
        .outerjoin(Invoice, and_(AuditLog.resource_id == Invoice.id, Invoice.org_id == org_id))
        .where(
            AuditLog.org_id == org_id,
            AuditLog.action.like("refund.%"),
        )
    )

    if is_staff:
        if customer_id is not None:
            stmt = stmt.where(Invoice.customer_id == customer_id)
    else:
        resolved_customer_id = await _resolve_customer_id_for_user(db, user_id=user_id, org_id=org_id)
        if customer_id is not None and (not resolved_customer_id or customer_id != resolved_customer_id):
            raise BillingForbiddenError("Customers cannot view another customer's refund history")
        if not resolved_customer_id:
            stmt = stmt.where(false())
        else:
            stmt = stmt.where(Invoice.customer_id == resolved_customer_id)

    if invoice_id is not None:
        stmt = stmt.where(AuditLog.resource_id == invoice_id)
    if action and action.strip():
        stmt = stmt.where(AuditLog.action == action.strip())

    applied_filters = canonicalize_filters(
        {
            "customer_id": customer_id if is_staff else None,
            "invoice_id": invoice_id,
            "action": action,
        }
    )
    scope_hash = compute_scope_hash(
        org_id=org_id,
        user_id=user_id,
        customer_id=resolved_customer_id,
        permissions=[p for p in permissions if p in _BILLING_SCOPE_PERMS],
    )
    return await paginate_keyset_query(
        db=db,
        base_stmt=stmt,
        count_stmt=stmt.with_only_columns(func.count(AuditLog.id)).order_by(None),
        resource="refund_history",
        org_id=org_id,
        user_id=user_id,
        scope_hash=scope_hash,
        sort_order=validated_sort,
        sort_specs=sort_specs,
        applied_filters=applied_filters,
        page_size=effective_page_size,
        cursor=cursor,
        include_total=include_total,
        key_extractor=lambda row: [row[0].created_at, row[0].id],
        item_serializer=_serialize_refund_history_row,
        tuple_rows=True,
    )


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

    invoice_currency = _get_invoice_currency(invoice)
    if payload.currency and payload.currency.strip().upper() != invoice_currency:
        raise BillingBadRequestError(
            f"Currency mismatch: invoice is denominated in {invoice_currency}, not {payload.currency.upper()}"
        )

    remaining_cents = _to_minor_units(invoice.amount) - _to_minor_units(invoice.refunded_amount)
    requested_cents = _to_minor_units(payload.amount)
    if requested_cents <= 0:
        raise BillingBadRequestError("Approval amount must be strictly greater than zero")
    if requested_cents > remaining_cents:
        remaining_balance = invoice.amount - invoice.refunded_amount
        raise BillingBadRequestError(
            f"Approval amount {payload.amount} exceeds remaining balance {remaining_balance}"
        )

    has_orchestrator_ctx = any(
        v is not None for v in (payload.job_id, payload.execution_id, payload.thread_id)
    )
    decision_id = uuid.uuid4() if has_orchestrator_ctx else None

    if decision_id is not None:
        await _validate_hitl_correlation_before_commit(
            org_id=org_id,
            invoice_id=invoice.id,
            amount=payload.amount,
            decision="approved",
            job_id=payload.job_id,
            execution_id=payload.execution_id,
            thread_id=payload.thread_id,
            mode=payload.mode,
        )

    lock_key: Optional[str] = None
    if decision_id is not None:
        lock_key = await _ensure_single_use_hitl_decision(
            db,
            org_id=org_id,
            invoice_id=invoice.id,
            decision_id=decision_id,
            job_id=payload.job_id,
            execution_id=payload.execution_id,
            thread_id=payload.thread_id,
        )

    expires_at = int(time.time()) + HITL_APPROVAL_TTL_SECONDS
    nonce = uuid.uuid4().hex
    signature = _sign_hitl_payload(
        operation="refund.approve",
        invoice_id=invoice.id,
        amount=payload.amount,
        currency=invoice_currency,
        org_id=org_id,
        approver_id=approver_id,
        expires_at=expires_at,
        nonce=nonce,
    )
    approval_token = f"{expires_at}.{approver_id}.{nonce}.{signature}"

    audit_details: dict[str, Any] = {
        "operation": "refund.approve",
        "amount": f"{Decimal(payload.amount).quantize(Decimal('0.01'))}",
        "currency": invoice_currency,
        "expires_at": expires_at,
        "approval_nonce": nonce,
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
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        await _release_hitl_decision_lock(lock_key)
        raise BillingConflictError("HITL decision already recorded for this paused execution") from exc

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
                "expires_at": expires_at,
            }
        )
        if not resume_dispatched:
            await db.rollback()
            await _release_hitl_decision_lock(lock_key)
            raise BillingUnavailableError("Failed to dispatch HITL decision to Orchestrator")

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if not resume_dispatched:
            await _release_hitl_decision_lock(lock_key)
        raise BillingConflictError("HITL decision already recorded for this paused execution") from exc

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

    has_orchestrator_ctx = any(
        v is not None for v in (payload.job_id, payload.execution_id, payload.thread_id)
    )
    if has_orchestrator_ctx:
        await _validate_hitl_correlation_before_commit(
            org_id=org_id,
            invoice_id=invoice.id,
            amount=payload.amount,
            decision="rejected",
            job_id=payload.job_id,
            execution_id=payload.execution_id,
            thread_id=payload.thread_id,
            mode=payload.mode,
        )

    decision_id = uuid.uuid4()
    lock_key = await _ensure_single_use_hitl_decision(
        db,
        org_id=org_id,
        invoice_id=invoice.id,
        decision_id=decision_id,
        job_id=payload.job_id,
        execution_id=payload.execution_id,
        thread_id=payload.thread_id,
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
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        await _release_hitl_decision_lock(lock_key)
        raise BillingConflictError("HITL decision already recorded for this paused execution") from exc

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
        if not resume_dispatched:
            await db.rollback()
            await _release_hitl_decision_lock(lock_key)
            raise BillingUnavailableError("Failed to dispatch HITL rejection to Orchestrator")

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if not resume_dispatched:
            await _release_hitl_decision_lock(lock_key)
        raise BillingConflictError("HITL decision already recorded for this paused execution") from exc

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
    Execute a refund serialized by (org_id, idempotency_key) advisory lock and
    Invoice row lock (SELECT ... FOR UPDATE), verifying canonical request_hash,
    minor-unit balance limits, HITL HMAC approval (> $100), payment provider state,
    and audit log uniqueness.
    """
    # Serialize concurrent requests sharing (org_id, idempotency_key) BEFORE DB check
    k1, k2 = _advisory_lock_keys("refund", f"{org_id}:{payload.idempotency_key}")
    await db.execute(text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": k1, "k2": k2})

    stmt = (
        select(Invoice)
        .where(Invoice.id == invoice_id, Invoice.org_id == org_id)
        .with_for_update()
    )
    invoice = (await db.execute(stmt)).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")

    invoice_currency = _get_invoice_currency(invoice)
    if payload.currency and payload.currency.strip().upper() != invoice_currency:
        raise BillingBadRequestError(
            f"Currency mismatch: invoice is in {invoice_currency}, not {payload.currency.upper()}"
        )

    normalized_amount = Decimal(payload.amount).quantize(Decimal("0.01"))
    request_hash = _compute_refund_request_hash(
        org_id=org_id,
        invoice_id=invoice_id,
        amount=normalized_amount,
        currency=invoice_currency,
        actor_id=actor_id,
    )

    cached_replay = await _find_redis_idempotent_refund(
        org_id=org_id,
        invoice_id=invoice_id,
        idempotency_key=payload.idempotency_key,
        requested_amount=normalized_amount,
        request_hash=request_hash,
    )
    if cached_replay is not None:
        return cached_replay

    unknown_stmt = select(AuditLog).where(
        AuditLog.org_id == org_id,
        AuditLog.action == "refund.unknown_state",
        AuditLog.details["idempotency_key"].astext == payload.idempotency_key,
    )
    existing_unknown = (await db.execute(unknown_stmt)).scalar_one_or_none()
    if existing_unknown is not None:
        settled_replay = await _find_db_idempotent_refund(
            db,
            org_id=org_id,
            invoice_id=invoice_id,
            idempotency_key=payload.idempotency_key,
            requested_amount=normalized_amount,
            request_hash=request_hash,
        )
        if settled_replay is not None:
            return settled_replay
        raise BillingUnknownStateError(
            "Previous refund execution state is unknown; reconcile payment provider outcome before retrying."
        )

    db_replay = await _find_db_idempotent_refund(
        db,
        org_id=org_id,
        invoice_id=invoice_id,
        idempotency_key=payload.idempotency_key,
        requested_amount=normalized_amount,
        request_hash=request_hash,
    )
    if db_replay is not None:
        return db_replay

    amount_cents = _to_minor_units(normalized_amount)
    remaining_cents = _to_minor_units(invoice.amount) - _to_minor_units(invoice.refunded_amount)
    remaining_balance = Decimal(remaining_cents) / Decimal("100.00")
    if amount_cents <= 0:
        raise BillingBadRequestError("Refund amount must be strictly greater than zero")
    if amount_cents > remaining_cents:
        raise BillingBadRequestError(
            f"Refund amount {normalized_amount} exceeds remaining unrefunded balance {remaining_balance:.2f}"
        )

    approval_signature: Optional[str] = None
    approval_nonce: Optional[str] = None
    if amount_cents > HITL_APPROVAL_THRESHOLD_CENTS:
        if not payload.approval_token:
            raise BillingBadRequestError(
                f"Refund amount ${normalized_amount} exceeds threshold $100.00 and requires an admin approval token",
                code="REQUIRES_APPROVAL",
            )
        approval_signature, approval_nonce = await _verify_and_check_approval_token(
            db,
            approval_token=payload.approval_token,
            invoice_id=invoice.id,
            amount=normalized_amount,
            currency=invoice_currency,
            org_id=org_id,
            actor_id=actor_id,
            actor_is_super_admin=actor_is_super_admin,
        )

    provider = get_payment_provider()
    try:
        receipt = await provider.execute_refund(
            org_id=org_id,
            invoice_id=invoice.id,
            amount=normalized_amount,
            currency=invoice_currency,
            idempotency_key=payload.idempotency_key,
            reason=payload.reason,
        )
    except PaymentTimeoutError as exc:
        record_audit_log(
            db,
            org_id=org_id,
            actor_id=actor_id,
            action="refund.unknown_state",
            resource_type="invoices",
            resource_id=invoice.id,
            details={
                "amount": str(normalized_amount),
                "currency": invoice_currency,
                "reason": payload.reason,
                "idempotency_key": payload.idempotency_key,
                "request_hash": request_hash,
                "approval_signature": approval_signature,
                "approval_nonce": approval_nonce,
                "provider_reference": exc.provider_reference,
                "state": "UNKNOWN_EXECUTION_STATE",
            },
        )
        await db.commit()
        raise BillingUnknownStateError(
            "Payment provider timed out after accepting refund; execution state is unknown and must be reconciled."
        ) from exc
    except PaymentDeclinedError as exc:
        record_audit_log(
            db,
            org_id=org_id,
            actor_id=actor_id,
            action="refund.failed",
            resource_type="invoices",
            resource_id=invoice.id,
            details={
                "amount": str(normalized_amount),
                "currency": invoice_currency,
                "reason": payload.reason,
                "idempotency_key": payload.idempotency_key,
                "provider_reference": exc.provider_reference,
            },
        )
        await db.commit()
        raise BillingBadRequestError(f"Payment provider declined refund: {exc}") from exc

    if receipt.outcome == PaymentOutcome.TIMEOUT_UNKNOWN:
        record_audit_log(
            db,
            org_id=org_id,
            actor_id=actor_id,
            action="refund.unknown_state",
            resource_type="invoices",
            resource_id=invoice.id,
            details={
                "amount": str(normalized_amount),
                "currency": invoice_currency,
                "reason": payload.reason,
                "idempotency_key": payload.idempotency_key,
                "request_hash": request_hash,
                "approval_signature": approval_signature,
                "approval_nonce": approval_nonce,
                "provider_reference": receipt.provider_reference,
                "state": "UNKNOWN_EXECUTION_STATE",
            },
        )
        await db.commit()
        raise BillingUnknownStateError(
            "Payment provider returned uncertain refund state; reconcile before retrying."
        )

    if receipt.outcome != PaymentOutcome.SUCCEEDED:
        raise BillingBadRequestError("Payment provider did not confirm refund success")

    new_refunded_cents = _to_minor_units(invoice.refunded_amount) + amount_cents
    invoice_cents = _to_minor_units(invoice.amount)
    invoice.refunded_amount = Decimal(new_refunded_cents) / Decimal("100.00")
    new_remaining = Decimal(max(0, invoice_cents - new_refunded_cents)) / Decimal("100.00")
    invoice.status = "refunded" if new_refunded_cents >= invoice_cents else "partially_refunded"

    audit_entry = record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action="refund.issue",
        resource_type="invoices",
        resource_id=invoice.id,
        details={
            "amount": str(normalized_amount),
            "currency": invoice_currency,
            "reason": payload.reason,
            "idempotency_key": payload.idempotency_key,
            "request_hash": request_hash,
            "approval_signature": approval_signature,
            "approval_nonce": approval_nonce,
            "provider_reference": receipt.provider_reference,
            "new_refunded_amount": str(invoice.refunded_amount),
            "new_status": invoice.status,
            "remaining_balance": str(new_remaining),
        },
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        db_replay = await _find_db_idempotent_refund(
            db,
            org_id=org_id,
            invoice_id=invoice_id,
            idempotency_key=payload.idempotency_key,
            requested_amount=payload.amount,
            request_hash=request_hash,
        )
        if db_replay is not None:
            return db_replay
        raise BillingConflictError(
            "Idempotency key conflict during concurrent refund execution"
        ) from exc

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
                "request_hash": request_hash,
                "audit_log_id": str(audit_entry.id),
            }),
            ex=IDEMPOTENCY_CACHE_TTL_SECONDS,
        )
    except Exception:
        pass

    return RefundResponse(
        invoice_id=invoice.id,
        amount=normalized_amount,
        status=invoice.status,
        refunded_amount=invoice.refunded_amount,
        remaining_balance=new_remaining,
        idempotency_key=payload.idempotency_key,
        audit_log_id=audit_entry.id,
        message="Refund executed successfully",
    )


async def reconcile_refund(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payload: ReconcileRefundRequest,
) -> RefundResponse:
    """Reconcile a previously uncertain (UNKNOWN_EXECUTION_STATE) refund with the payment provider."""
    k1, k2 = _advisory_lock_keys("refund", f"{org_id}:{payload.idempotency_key}")
    await db.execute(text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": k1, "k2": k2})

    invoice = (
        await db.execute(
            select(Invoice).where(Invoice.id == invoice_id, Invoice.org_id == org_id).with_for_update()
        )
    ).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")

    existing_issue = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.org_id == org_id,
                AuditLog.action == "refund.issue",
                AuditLog.details["idempotency_key"].astext == payload.idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if existing_issue is not None:
        details = existing_issue.details or {}
        settled_amount = Decimal(str(details.get("amount", "0.00"))).quantize(Decimal("0.01"))
        remaining = max(Decimal("0.00"), invoice.amount - invoice.refunded_amount)
        return RefundResponse(
            invoice_id=invoice.id,
            amount=settled_amount,
            status=invoice.status,
            refunded_amount=invoice.refunded_amount,
            remaining_balance=remaining,
            idempotency_key=payload.idempotency_key,
            audit_log_id=existing_issue.id,
            message="Idempotent replay: refund already settled during reconciliation",
        )

    unknown_entry = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.org_id == org_id,
                AuditLog.action == "refund.unknown_state",
                AuditLog.resource_id == invoice.id,
                AuditLog.details["idempotency_key"].astext == payload.idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if unknown_entry is None:
        raise BillingNotFoundError("No pending unknown-state refund found for idempotency_key")

    unknown_details = unknown_entry.details or {}
    receipt = await get_payment_provider().get_refund_status(
        org_id=org_id,
        invoice_id=invoice.id,
        idempotency_key=payload.idempotency_key,
        provider_reference=payload.provider_reference or unknown_details.get("provider_reference"),
    )
    if receipt.outcome == PaymentOutcome.TIMEOUT_UNKNOWN:
        raise BillingUnknownStateError("Payment provider still reports uncertain state")
    if receipt.outcome == PaymentOutcome.FAILED:
        audit_entry = record_audit_log(
            db,
            org_id=org_id,
            actor_id=actor_id,
            action="refund.reconcile_failed",
            resource_type="invoices",
            resource_id=invoice.id,
            details={
                "idempotency_key": payload.idempotency_key,
                "provider_reference": receipt.provider_reference,
                "amount": str(unknown_details.get("amount", "0.00")),
            },
        )
        await db.commit()
        raise BillingBadRequestError(
            f"Reconciliation confirmed payment provider failed/cancelled refund (audit_id={audit_entry.id})"
        )

    settled_amount = Decimal(str(unknown_details.get("amount", str(receipt.amount)))).quantize(Decimal("0.01"))
    amount_cents = _to_minor_units(settled_amount)
    remaining_cents = _to_minor_units(invoice.amount) - _to_minor_units(invoice.refunded_amount)
    if amount_cents > remaining_cents:
        raise BillingConflictError("Reconciled refund amount exceeds remaining invoice balance")

    new_refunded_cents = _to_minor_units(invoice.refunded_amount) + amount_cents
    invoice_cents = _to_minor_units(invoice.amount)
    invoice.refunded_amount = Decimal(new_refunded_cents) / Decimal("100.00")
    new_remaining = Decimal(max(0, invoice_cents - new_refunded_cents)) / Decimal("100.00")
    invoice.status = "refunded" if new_refunded_cents >= invoice_cents else "partially_refunded"

    audit_entry = record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action="refund.issue",
        resource_type="invoices",
        resource_id=invoice.id,
        details={
            "amount": str(settled_amount),
            "currency": invoice.currency.upper(),
            "reason": unknown_details.get("reason", "Reconciled after provider timeout"),
            "idempotency_key": payload.idempotency_key,
            "request_hash": unknown_details.get("request_hash"),
            "approval_signature": unknown_details.get("approval_signature"),
            "approval_nonce": unknown_details.get("approval_nonce"),
            "provider_reference": receipt.provider_reference,
            "reconciled": True,
            "new_refunded_amount": str(invoice.refunded_amount),
            "new_status": invoice.status,
            "remaining_balance": str(new_remaining),
        },
    )
    await db.commit()
    await db.refresh(invoice)
    return RefundResponse(
        invoice_id=invoice.id,
        amount=settled_amount,
        status=invoice.status,
        refunded_amount=invoice.refunded_amount,
        remaining_balance=new_remaining,
        idempotency_key=payload.idempotency_key,
        audit_log_id=audit_entry.id,
        message="Refund reconciled and applied successfully",
    )


async def handle_payment_callback(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payload: PaymentCallbackRequest,
) -> RefundResponse:
    """Idempotently process an external payment-gateway webhook/callback without double-refunding."""
    k1, k2 = _advisory_lock_keys("refund", f"{org_id}:{payload.idempotency_key}")
    await db.execute(text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": k1, "k2": k2})

    invoice = (
        await db.execute(
            select(Invoice).where(Invoice.id == invoice_id, Invoice.org_id == org_id).with_for_update()
        )
    ).scalar_one_or_none()
    if not invoice:
        raise BillingNotFoundError("Invoice not found")

    if payload.currency.strip().upper() != invoice.currency.upper():
        raise BillingBadRequestError(
            f"Callback currency mismatch: invoice is {invoice.currency}, got {payload.currency}"
        )

    existing_issue = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.org_id == org_id,
                AuditLog.action == "refund.issue",
                or_(
                    AuditLog.details["idempotency_key"].astext == payload.idempotency_key,
                    AuditLog.details["provider_reference"].astext == payload.provider_reference,
                ),
            )
        )
    ).scalar_one_or_none()
    if existing_issue is not None:
        details = existing_issue.details or {}
        settled_amount = Decimal(str(details.get("amount", str(payload.amount)))).quantize(Decimal("0.01"))
        remaining = max(Decimal("0.00"), invoice.amount - invoice.refunded_amount)
        return RefundResponse(
            invoice_id=invoice.id,
            amount=settled_amount,
            status=invoice.status,
            refunded_amount=invoice.refunded_amount,
            remaining_balance=remaining,
            idempotency_key=payload.idempotency_key,
            audit_log_id=existing_issue.id,
            message="Duplicate payment callback ignored idempotently",
        )

    if payload.status == "failed":
        audit_entry = record_audit_log(
            db,
            org_id=org_id,
            actor_id=actor_id,
            action="refund.failed",
            resource_type="invoices",
            resource_id=invoice.id,
            details={
                "idempotency_key": payload.idempotency_key,
                "provider_reference": payload.provider_reference,
                "amount": str(Decimal(payload.amount).quantize(Decimal("0.01"))),
            },
        )
        await db.commit()
        raise BillingBadRequestError(f"Callback recorded failed payment (audit_id={audit_entry.id})")

    normalized_amount = Decimal(payload.amount).quantize(Decimal("0.01"))
    amount_cents = _to_minor_units(normalized_amount)
    remaining_cents = _to_minor_units(invoice.amount) - _to_minor_units(invoice.refunded_amount)
    if amount_cents > remaining_cents:
        raise BillingConflictError("Callback refund amount exceeds remaining invoice balance")

    new_refunded_cents = _to_minor_units(invoice.refunded_amount) + amount_cents
    invoice_cents = _to_minor_units(invoice.amount)
    invoice.refunded_amount = Decimal(new_refunded_cents) / Decimal("100.00")
    new_remaining = Decimal(max(0, invoice_cents - new_refunded_cents)) / Decimal("100.00")
    invoice.status = "refunded" if new_refunded_cents >= invoice_cents else "partially_refunded"

    audit_entry = record_audit_log(
        db,
        org_id=org_id,
        actor_id=actor_id,
        action="refund.issue",
        resource_type="invoices",
        resource_id=invoice.id,
        details={
            "amount": str(normalized_amount),
            "currency": invoice.currency.upper(),
            "reason": "Settled via payment gateway callback",
            "idempotency_key": payload.idempotency_key,
            "provider_reference": payload.provider_reference,
            "callback": True,
            "new_refunded_amount": str(invoice.refunded_amount),
            "new_status": invoice.status,
            "remaining_balance": str(new_remaining),
        },
    )
    await db.commit()
    await db.refresh(invoice)
    return RefundResponse(
        invoice_id=invoice.id,
        amount=normalized_amount,
        status=invoice.status,
        refunded_amount=invoice.refunded_amount,
        remaining_balance=new_remaining,
        idempotency_key=payload.idempotency_key,
        audit_log_id=audit_entry.id,
        message="Refund settled via payment callback",
    )
