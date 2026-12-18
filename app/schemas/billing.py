"""
Pydantic Schemas for Invoices, HITL Refund Pre-Approvals/Rejections, and Refund Executions.
Enforces Decimal financial precision and CONTRACTS.md v4.1 specifications.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class InvoiceResponse(BaseModel):
    """Public representation of an invoice."""

    id: uuid.UUID
    org_id: uuid.UUID
    customer_id: uuid.UUID
    ticket_id: Optional[uuid.UUID] = None
    product_name: str
    amount: Decimal
    currency: str = "USD"
    status: str
    refunded_amount: Decimal
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ApproveRefundRequest(BaseModel):
    """Payload to request an admin HITL refund pre-approval token and optional Orchestrator resume."""

    amount: Decimal = Field(..., gt=Decimal("0.00"), description="Refund amount to approve")
    currency: Optional[str] = Field(
        None,
        min_length=3,
        max_length=10,
        description="Expected invoice currency (e.g. 'USD'); validated against invoice currency",
    )
    requested_by: Optional[uuid.UUID] = Field(
        None,
        description="Optional requester user_id for separation-of-duties validation",
    )
    job_id: Optional[uuid.UUID] = Field(None, description="Paused chat job UUID to resume")
    execution_id: Optional[uuid.UUID] = Field(None, description="Paused Orchestrator execution UUID")
    thread_id: Optional[uuid.UUID] = Field(None, description="Conversation / thread UUID")
    mode: Optional[Literal["customer", "copilot"]] = Field(
        None,
        description="Conversation channel of the paused Orchestrator execution",
    )
    reason: Optional[str] = Field(None, min_length=3, max_length=500)
    idempotency_key: Optional[str] = Field(None, min_length=8, max_length=128)


class ApproveRefundResponse(BaseModel):
    """Signed HMAC approval token response and resume dispatch status."""

    invoice_id: uuid.UUID
    amount: Decimal
    approval_token: str
    expires_at: int
    decision_id: Optional[uuid.UUID] = None
    resume_dispatched: bool = False


class RejectRefundRequest(BaseModel):
    """Payload to reject a paused HITL refund request and notify Orchestrator."""

    amount: Decimal = Field(..., gt=Decimal("0.00"), description="Requested refund amount being rejected")
    reason: str = Field(..., min_length=3, max_length=500, description="Rejection reason")
    requested_by: Optional[uuid.UUID] = Field(None, description="Optional requester user_id")
    job_id: Optional[uuid.UUID] = Field(None, description="Paused chat job UUID")
    execution_id: Optional[uuid.UUID] = Field(None, description="Paused Orchestrator execution UUID")
    thread_id: Optional[uuid.UUID] = Field(None, description="Conversation / thread UUID")
    mode: Optional[Literal["customer", "copilot"]] = Field(
        None,
        description="Conversation channel of the paused Orchestrator execution",
    )


class RejectRefundResponse(BaseModel):
    """Confirmation of a recorded HITL refund rejection."""

    invoice_id: uuid.UUID
    decision_id: uuid.UUID
    status: Literal["rejected"] = "rejected"
    resume_dispatched: bool = False
    audit_log_id: uuid.UUID


class RefundRequest(BaseModel):
    """Payload to execute a refund against an invoice."""

    amount: Decimal = Field(..., gt=Decimal("0.00"), description="Refund amount to issue")
    currency: Optional[str] = Field(
        None,
        min_length=3,
        max_length=10,
        description="Expected invoice currency (e.g. 'USD'); validated against invoice currency",
    )
    reason: str = Field(..., min_length=3, max_length=500, description="Business justification for refund")
    idempotency_key: str = Field(
        ...,
        min_length=8,
        max_length=128,
        description="Unique client idempotency key to prevent double charging/refunding",
    )
    approval_token: Optional[str] = Field(
        None,
        description="HMAC signed approval token (mandatory if amount > 100.00)",
    )


class InternalRefundRequest(RefundRequest):
    """Internal service-to-service refund execution payload (verified live in PostgreSQL)."""

    actor_id: uuid.UUID = Field(..., description="Acting user UUID whose live permissions are verified")
    org_id: uuid.UUID = Field(..., description="Tenant organization UUID")


class RefundResponse(BaseModel):
    """Result of a completed or idempotently replayed refund operation."""

    invoice_id: uuid.UUID
    amount: Decimal
    status: str
    refunded_amount: Decimal
    remaining_balance: Decimal
    idempotency_key: str
    audit_log_id: uuid.UUID
    message: str


class ReconcileRefundRequest(BaseModel):
    """Payload to reconcile an uncertain or timed-out refund attempt with the payment provider."""

    idempotency_key: str = Field(..., min_length=8, max_length=128)
    provider_reference: Optional[str] = Field(None, max_length=128)


class PaymentCallbackRequest(BaseModel):
    """Webhook / payment callback payload from external payment gateway."""

    idempotency_key: str = Field(..., min_length=8, max_length=128)
    provider_reference: str = Field(..., min_length=4, max_length=128)
    status: Literal["succeeded", "failed"]
    amount: Decimal = Field(..., gt=Decimal("0.00"))
    currency: str = Field(default="USD", min_length=3, max_length=10)


class RefundHistoryItemResponse(BaseModel):
    """Paginated refund lifecycle audit item scoped to tenant and billing RBAC."""

    id: uuid.UUID
    org_id: uuid.UUID
    invoice_id: Optional[uuid.UUID] = None
    customer_id: Optional[uuid.UUID] = None
    actor_id: Optional[uuid.UUID] = None
    action: str
    amount: Optional[Decimal] = None
    currency: str = "USD"
    reason: Optional[str] = None
    invoice_status: Optional[str] = None
    product_name: Optional[str] = None
    idempotency_key: Optional[str] = None
    created_at: datetime
