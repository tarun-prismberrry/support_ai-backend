"""Sandbox payment provider abstraction and reconciliation state machine."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Protocol


class PaymentOutcome(str, Enum):
    """Normalized outcome returned by an external payment gateway."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMEOUT_UNKNOWN = "TIMEOUT_UNKNOWN"


class PaymentTimeoutError(RuntimeError):
    """Raised when payment gateway times out after accepting/dispatching a refund request."""

    def __init__(self, message: str, *, provider_reference: str | None = None) -> None:
        super().__init__(message)
        self.provider_reference = provider_reference


class PaymentDeclinedError(RuntimeError):
    """Raised when the payment gateway deterministically declines or fails the refund."""

    def __init__(self, message: str, *, provider_reference: str | None = None) -> None:
        super().__init__(message)
        self.provider_reference = provider_reference


@dataclass(frozen=True)
class RefundExecutionReceipt:
    """Verified provider receipt proving refund outcome."""

    outcome: PaymentOutcome
    provider_reference: str
    amount: Decimal
    currency: str


class PaymentProvider(Protocol):
    """Interface for executing and reconciling invoice refunds with external gateways."""

    async def execute_refund(
        self,
        *,
        org_id: uuid.UUID,
        invoice_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        idempotency_key: str,
        reason: str,
    ) -> RefundExecutionReceipt:
        """Execute a refund against the payment gateway."""

    async def get_refund_status(
        self,
        *,
        org_id: uuid.UUID,
        invoice_id: uuid.UUID,
        idempotency_key: str,
        provider_reference: str | None = None,
    ) -> RefundExecutionReceipt:
        """Query the payment gateway to reconcile an uncertain or timed-out refund."""


class SandboxPaymentProvider:
    """Deterministic sandbox payment gateway for local development and tests."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], RefundExecutionReceipt] = {}

    async def execute_refund(
        self,
        *,
        org_id: uuid.UUID,
        invoice_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        idempotency_key: str,
        reason: str,
    ) -> RefundExecutionReceipt:
        key = (str(org_id), idempotency_key)
        existing = self._records.get(key)
        if existing is not None:
            return existing

        ref = f"sbx_ref_{uuid.uuid5(uuid.NAMESPACE_URL, f'{org_id}:{invoice_id}:{idempotency_key}').hex[:16]}"
        receipt = RefundExecutionReceipt(
            outcome=PaymentOutcome.SUCCEEDED,
            provider_reference=ref,
            amount=amount.quantize(Decimal("0.01")),
            currency=currency.upper(),
        )
        self._records[key] = receipt
        return receipt

    async def get_refund_status(
        self,
        *,
        org_id: uuid.UUID,
        invoice_id: uuid.UUID,
        idempotency_key: str,
        provider_reference: str | None = None,
    ) -> RefundExecutionReceipt:
        key = (str(org_id), idempotency_key)
        existing = self._records.get(key)
        if existing is not None:
            return existing
        ref = provider_reference or (
            f"sbx_ref_{uuid.uuid5(uuid.NAMESPACE_URL, f'{org_id}:{invoice_id}:{idempotency_key}').hex[:16]}"
        )
        return RefundExecutionReceipt(
            outcome=PaymentOutcome.FAILED,
            provider_reference=ref,
            amount=Decimal("0.00"),
            currency="USD",
        )


_default_provider: PaymentProvider = SandboxPaymentProvider()


def get_payment_provider() -> PaymentProvider:
    """Return the active PaymentProvider instance."""
    return _default_provider


def set_payment_provider(provider: PaymentProvider | None) -> None:
    """Override the active PaymentProvider (primarily for sandbox/fault-injection tests)."""
    global _default_provider
    _default_provider = provider if provider is not None else SandboxPaymentProvider()
